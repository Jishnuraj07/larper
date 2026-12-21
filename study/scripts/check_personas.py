"""Count tokens per persona, check the C1 length control, and prove only the persona block differs.

    study/.venv/Scripts/python study/scripts/check_personas.py        (from the larper root)

It renders each condition's full builder system prompt with larper's own code
(study/scripts/render_prompts.ts), then:

1. confirms the themed persona files are verbatim copies of larper's theme text,
2. counts persona and full-prompt tokens with the manifest's tokenizer,
3. fails if C1 is more than +-5% off the mean of C3 and C4,
4. writes each prompt to study/personas/prompts/<id>.txt and a diff against C0
   to prompts/<id>.diff, failing if anything other than the persona block differs,
5. records the counts and prompt hashes in manifest.json (headless runs log them).

Exit code 0 when every check passes, 1 otherwise.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from huggingface_hub import hf_hub_download
from tokenizers import Tokenizer

STUDY = Path(__file__).resolve().parents[1]
LARPER = STUDY.parent
MANIFEST = STUDY / "personas" / "manifest.json"
OUT = STUDY / "personas" / "prompts"
TOLERANCE = 0.05


def render(manifest_path: Path) -> dict:
    npx = "npx.cmd" if sys.platform == "win32" else "npx"
    r = subprocess.run(
        [npx, "tsx", "study/scripts/render_prompts.ts", str(manifest_path)],
        cwd=LARPER, capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL,
    )
    if r.returncode != 0:
        sys.exit(f"render_prompts.ts failed:\n{r.stderr}")
    return json.loads(r.stdout)


def main() -> int:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    # tokenizers 1.x encodes through a compiled tokenizer.
    tok = Tokenizer.from_file(hf_hub_download(manifest["tokenizer"], "tokenizer.json")).compile()
    count = lambda s: len(tok.encode(s, add_special_tokens=False).ids) if s else 0

    data = render(MANIFEST)
    prompts, personas, themed = data["prompts"], data["personas"], data["themed"]
    ok = True

    for cid, text in themed.items():
        if personas[cid] != text.strip():
            print(f"FAIL {cid}: {manifest['conditions'][cid]['file']} differs from the {manifest['conditions'][cid]['theme']} theme text. "
                  "Run: npx tsx study/scripts/render_prompts.ts --write-themed")
            ok = False

    if personas.get("C0"):
        print("FAIL C0 must be empty")
        ok = False

    tokens = {cid: count(p) for cid, p in personas.items()}
    target = (tokens["C3"] + tokens["C4"]) / 2
    off = (tokens["C1"] - target) / target
    print(f"persona tokens ({manifest['tokenizer']}): " + ", ".join(f"{c}={n}" for c, n in tokens.items()))
    print(f"C1 vs mean(C3, C4) = {tokens['C1']} vs {target:.1f}: {off:+.1%} (limit +-{TOLERANCE:.0%})")
    if abs(off) > TOLERANCE:
        print("FAIL C1 is not length-matched")
        ok = False

    OUT.mkdir(parents=True, exist_ok=True)
    base = prompts["C0"]
    base_lines = base.splitlines(keepends=True)
    for cid, prompt in prompts.items():
        (OUT / f"{cid}.txt").write_text(prompt, encoding="utf-8", newline="\n")
        if cid == "C0":
            continue
        diff = "".join(difflib.unified_diff(base_lines, prompt.splitlines(keepends=True), "C0.txt", f"{cid}.txt", n=1))
        (OUT / f"{cid}.diff").write_text(diff, encoding="utf-8", newline="\n")
        # Only the persona block may differ: removing it (and its separator) must give back C0 exactly.
        block = "\n\n" + personas[cid]
        if prompt.count(block) != 1 or prompt.replace(block, "", 1) != base:
            print(f"FAIL {cid}: the prompt differs from C0 outside the persona block (see {OUT / (cid + '.diff')})")
            ok = False
        else:
            added = [l for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++")]
            removed = [l for l in diff.splitlines() if l.startswith("-") and not l.startswith("---")]
            print(f"ok   {cid}: differs from C0 only by the persona block (+{len(added)} line(s), -{len(removed)})")

    for cid, entry in manifest["conditions"].items():
        entry["tokens"] = tokens[cid]
        entry["system_prompt_tokens"] = count(prompts[cid])
        entry["system_prompt_sha256"] = hashlib.sha256(prompts[cid].encode("utf-8")).hexdigest()
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    print("system prompt tokens: " + ", ".join(f"{c}={e['system_prompt_tokens']}" for c, e in manifest["conditions"].items()))
    print("PASS" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
