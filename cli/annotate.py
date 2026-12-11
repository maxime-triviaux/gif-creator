#!/usr/bin/env python3
"""Annote les répliques d'un épisode avec un LLM : réutilisable comme GIF de réaction ?
Pour exprimer quoi ? Avec quels mots-clés d'intention ?

Passe par les outils en ligne de commande, connectés à ton abonnement (pas de clé API) :
  - Claude Code (`claude`)  : https://claude.com/claude-code
  - Codex (`codex`)         : npm install -g @openai/codex, puis `codex login`

Usage :
  python cli/annotate.py --livre 1 --numero 5                     # Claude et Codex, puis comparaison
  python cli/annotate.py --livre 1 --numero 5 --moteur claude     # un seul moteur
  python cli/annotate.py --livre 1 --numero 5 --refaire           # relance même si déjà annoté

Les résultats vont dans data/annotations/<moteur>/L1E005.json, la comparaison dans
data/annotations/comparaison/L1E005.md.
"""
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from db import DATA_DIR, DEFAULT_DB, connect

OUTPUT_DIR = DATA_DIR / "annotations"
TIMEOUT = 30 * 60  # seconds, per engine call
MIN_SCORE = 3      # the model only lists cues scored at least this

DEFAULT_MODELS = {
    "claude": "opus",            # alias of the latest Opus
    "codex": "gpt-6.2-astra",    # Codex's model for "demanding reasoning"
}

# Strict enough for both: Codex (OpenAI structured outputs) wants every property in `required`
# and `additionalProperties: false`. Ranges are checked by validate() instead.
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["repliques"],
    "properties": {
        "repliques": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["cue_id", "reutilisable", "usage", "intentions"],
                "properties": {
                    "cue_id": {"type": "integer"},
                    "reutilisable": {"type": "integer"},
                    "usage": {"type": "string"},
                    "intentions": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
}

INSTRUCTIONS = f"""\
Tu aides à construire une application qui propose des GIF de réaction tirés de la série
Kaamelott. Quelqu'un veut exprimer quelque chose dans une conversation (« je n'ai rien compris »,
« quelle idée débile », « je suis crevé ») et l'application doit lui proposer des répliques qui
collent, y compris celles qu'il a oubliées.

Voici la transcription automatique (Whisper) d'un épisode, une réplique par ligne :
[identifiant] (minute:seconde) texte
La transcription peut contenir des erreurs ; une phrase peut être coupée sur plusieurs lignes.

Ta tâche : repérer les répliques qui fonctionnent comme GIF de réaction, envoyées seules,
hors contexte, en réponse à un message.

Pour chacune, donne :
- cue_id : l'identifiant entre crochets. Si la réplique s'étend sur plusieurs lignes, prends la
  ligne qui porte la chute.
- reutilisable : une note de 1 à 5.
    5 = culte ou immédiatement parlante, marche pour n'importe qui dans beaucoup de situations
    4 = très bonne réaction, sens clair sans connaître l'épisode
    3 = utilisable dans des situations plus précises
    2 = ne marche que si on connaît la scène
    1 = liée à l'intrigue, sans intérêt comme réaction
  Ne liste QUE les répliques notées {MIN_SCORE} ou plus. Mieux vaut peu de répliques justes que
  beaucoup de répliques moyennes.
- usage : une phrase qui décrit la situation où on l'enverrait. Décris le sens d'usage, pas le
  sens littéral : « C'est pas faux » s'envoie quand on n'a rien compris mais qu'on fait
  semblant d'approuver.
- intentions : 5 à 10 mots-clés ou courtes expressions en minuscules, ce que la personne veut
  exprimer, avec synonymes et formulations familières qu'elle pourrait taper dans une
  recherche (ex. « incompréhension », « rien pigé », « largué », « faire semblant »).

Réponds uniquement avec l'objet JSON demandé.
"""


def find_episode(con, book, number):
    episode = con.execute("SELECT * FROM episodes WHERE livre=? AND numero=?",
                          (book, number)).fetchone()
    if episode is None:
        sys.exit(f"Épisode introuvable dans la base : Livre {book}, ép. {number}.")
    cues = con.execute("SELECT id, debut, fin, texte FROM cues WHERE episode_id=? ORDER BY debut",
                       (episode["id"],)).fetchall()
    if not cues:
        sys.exit(f"L'épisode Livre {book}, ép. {number} n'a aucune réplique dans la base.")
    return episode, cues


def mmss(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes:02d}:{seconds:02d}"


def build_prompt(episode, cues):
    title = f" – {episode['titre']}" if episode["titre"] else ""
    lines = [f"[{c['id']}] ({mmss(c['debut'])}) {c['texte']}" for c in cues]
    return (f"{INSTRUCTIONS}\nÉpisode : Livre {episode['livre']}, épisode {episode['numero']}{title}\n\n"
            + "\n".join(lines) + "\n")


def need(binary):
    path = shutil.which(binary)
    if path is None:
        raise RuntimeError(f"`{binary}` introuvable dans le PATH.")
    return path


def run(command, prompt, cwd):
    """Runs an engine command with the prompt on stdin. Returns its stdout."""
    proc = subprocess.run(command, input=prompt, capture_output=True, text=True,
                          cwd=cwd, timeout=TIMEOUT)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip()[-2000:]
        raise RuntimeError(f"code de sortie {proc.returncode}\n{tail}")
    return proc.stdout


def call_claude(prompt, model, workdir):
    """Claude Code in print mode, without tools, with the schema enforced. Returns (data, usage)."""
    out = run([need("claude"), "-p",
               "--model", model, "--effort", "high",
               "--tools", "", "--strict-mcp-config", "--no-session-persistence",
               "--system-prompt", "Tu annotes des transcriptions. Réponds selon le schéma JSON donné.",
               "--json-schema", json.dumps(SCHEMA),
               "--output-format", "json"], prompt, workdir)
    envelope = json.loads(out)
    if envelope.get("is_error"):
        raise RuntimeError(envelope.get("result") or "erreur sans message")
    data = envelope.get("structured_output") or parse_json(envelope.get("result", ""))
    usage = {"cout_usd": envelope.get("total_cost_usd"),
             "modeles": list(envelope.get("modelUsage", {})),
             "tokens": envelope.get("usage")}
    return data, usage


def call_codex(prompt, model, workdir):
    """Codex in exec mode, read-only sandbox, final message constrained by the schema."""
    schema_file = Path(workdir) / "schema.json"
    schema_file.write_text(json.dumps(SCHEMA))
    answer_file = Path(workdir) / "answer.json"
    run([need("codex"), "exec", "-",
         "--model", model, "-c", 'model_reasoning_effort="high"',
         "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral", "--color", "never",
         "--cd", str(workdir),
         "--output-schema", str(schema_file),
         "--output-last-message", str(answer_file)], prompt, workdir)
    return parse_json(answer_file.read_text()), {"modeles": [model]}


ENGINES = {"claude": call_claude, "codex": call_codex}


def parse_json(text):
    """JSON object from a model answer, tolerating a ```json fence around it."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    return json.loads(text)


def validate(data, cues):
    """Keeps the well-formed entries about cues of this episode. Returns (entries, warnings)."""
    texts = {c["id"]: c["texte"] for c in cues}
    entries, warnings, seen = [], [], set()
    for item in data.get("repliques", []):
        cue_id = item.get("cue_id")
        if cue_id not in texts:
            warnings.append(f"cue_id inconnu dans cet épisode : {cue_id}")
            continue
        if cue_id in seen:
            warnings.append(f"cue_id en double, gardé une fois : {cue_id}")
            continue
        score = item.get("reutilisable")
        if not isinstance(score, int) or not 1 <= score <= 5:
            warnings.append(f"note invalide pour {cue_id} : {score!r}")
            continue
        seen.add(cue_id)
        entries.append({
            "cue_id": cue_id,
            "texte": texts[cue_id],
            "reutilisable": score,
            "usage": str(item.get("usage", "")).strip(),
            "intentions": [str(i).strip().lower() for i in item.get("intentions", []) if str(i).strip()],
        })
    order = {c["id"]: i for i, c in enumerate(cues)}
    entries.sort(key=lambda e: order[e["cue_id"]])
    return entries, warnings


def annotate(engine, model, episode, cues, prompt, out_file):
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=f"annotate-{engine}-") as workdir:
        data, usage = ENGINES[engine](prompt, model, workdir)
    entries, warnings = validate(data, cues)
    result = {
        "episode": {"id": episode["id"], "livre": episode["livre"], "numero": episode["numero"],
                    "titre": episode["titre"]},
        "moteur": engine,
        "modele": model,
        "annote_le": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "duree_s": round(time.monotonic() - started, 1),
        "consommation": usage,
        "avertissements": warnings,
        "repliques": entries,
    }
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def compare(results, cues, out_file):
    """Side-by-side Markdown report of several engines' annotations of one episode."""
    engines = list(results)
    by_engine = {e: {r["cue_id"]: r for r in results[e]["repliques"]} for e in engines}
    picked = set().union(*by_engine.values())
    common = set.intersection(*(set(m) for m in by_engine.values()))

    ep = next(iter(results.values()))["episode"]
    title = f" – {ep['titre']}" if ep["titre"] else ""
    lines = [f"# Livre {ep['livre']}, épisode {ep['numero']}{title}", "",
             "| | " + " | ".join(engines) + " |", "|---|" + "---|" * len(engines)]
    rows = [("Modèle", lambda r: r["modele"]),
            ("Durée", lambda r: f"{r['duree_s']:.0f} s"),
            ("Coût", lambda r: (f"{r['consommation']['cout_usd']:.2f} $"
                                if r["consommation"].get("cout_usd") is not None else "–")),
            ("Répliques retenues", lambda r: str(len(r["repliques"]))),
            ("Notées 5 / 4 / 3", lambda r: " / ".join(
                str(sum(x["reutilisable"] == s for x in r["repliques"])) for s in (5, 4, 3))),
            ("Avertissements", lambda r: str(len(r["avertissements"])))]
    for label, value in rows:
        lines.append(f"| {label} | " + " | ".join(value(results[e]) for e in engines) + " |")
    lines += ["", f"Retenues par tous : {len(common)} sur {len(picked)} répliques retenues au total.", ""]

    for cue in cues:
        if cue["id"] not in picked:
            continue
        mark = "" if cue["id"] in common else " *(pas retenue par tous)*"
        lines += [f"## ({mmss(cue['debut'])}) « {cue['texte']} »{mark}", ""]
        for e in engines:
            r = by_engine[e].get(cue["id"])
            if r is None:
                lines.append(f"- **{e}** : non retenue")
            else:
                lines.append(f"- **{e}** ({r['reutilisable']}/5) : {r['usage']}  \n"
                             f"  _{', '.join(r['intentions'])}_")
        lines.append("")

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text("\n".join(lines))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--livre", type=int, required=True)
    ap.add_argument("--numero", type=int, required=True)
    ap.add_argument("--moteur", nargs="+", choices=list(ENGINES), default=list(ENGINES),
                    help="Moteur(s) à utiliser (défaut : les deux)")
    ap.add_argument("--modele-claude", default=DEFAULT_MODELS["claude"])
    ap.add_argument("--modele-codex", default=DEFAULT_MODELS["codex"])
    ap.add_argument("--refaire", action="store_true", help="Relance même si le fichier existe déjà")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    args = ap.parse_args()

    episode, cues = find_episode(connect(args.db), args.livre, args.numero)
    prompt = build_prompt(episode, cues)
    name = f"L{episode['livre']}E{episode['numero']:03d}"
    models = {"claude": args.modele_claude, "codex": args.modele_codex}
    print(f"Livre {episode['livre']}, ép. {episode['numero']} : {len(cues)} répliques, "
          f"prompt de {len(prompt)} caractères.")

    results, todo = {}, []
    for engine in args.moteur:
        out_file = OUTPUT_DIR / engine / f"{name}.json"
        if out_file.exists() and not args.refaire:
            print(f"[{engine}] déjà annoté, repris de {out_file} (--refaire pour relancer)")
            results[engine] = json.loads(out_file.read_text())
        else:
            todo.append((engine, out_file))

    # The engines are independent: run them at the same time
    with ThreadPoolExecutor(max_workers=max(1, len(todo))) as pool:
        futures = {engine: pool.submit(annotate, engine, models[engine], episode, cues, prompt, out_file)
                   for engine, out_file in todo}
        for engine, out_file in todo:
            print(f"[{engine}] annotation en cours avec {models[engine]}…", flush=True)
        for engine, out_file in todo:
            try:
                result = futures[engine].result()
            except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as e:
                print(f"[{engine}] échec : {e}", file=sys.stderr)
                continue
            results[engine] = result
            print(f"[{engine}] {len(result['repliques'])} répliques retenues en {result['duree_s']:.0f} s "
                  f"→ {out_file}")
            for warning in result["avertissements"]:
                print(f"[{engine}]   ! {warning}")

    if len(results) > 1:
        report = OUTPUT_DIR / "comparaison" / f"{name}.md"
        compare(results, cues, report)
        print(f"Comparaison : {report}")
    if len(results) < len(args.moteur):
        sys.exit(1)


if __name__ == "__main__":
    main()
