"""Build the Russian user guide PDF with headless Chrome on Windows."""
from html import escape
from pathlib import Path
import re
import shutil
import subprocess


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "user_guide.md"
OUTPUT = ROOT.parent / "РУКОВОДСТВО_MVP_Радар.pdf"


def markdown_to_html(text: str) -> str:
    blocks = []
    in_code = False
    code = []
    for line in text.splitlines():
        if line.startswith("```"):
            if in_code:
                blocks.append("<pre><code>" + escape("\n".join(code)) + "</code></pre>")
                code = []
            in_code = not in_code
            continue
        if in_code:
            code.append(line)
            continue
        if not line.strip():
            continue
        if line.startswith("### "):
            blocks.append(f"<h3>{escape(line[4:])}</h3>")
        elif line.startswith("## "):
            blocks.append(f"<h2>{escape(line[3:])}</h2>")
        elif line.startswith("# "):
            blocks.append(f"<h1>{escape(line[2:])}</h1>")
        elif line.startswith("- "):
            blocks.append(f"<li>{escape(line[2:])}</li>")
        else:
            value = escape(line)
            value = re.sub(r"`([^`]+)`", r"<code>\1</code>", value)
            blocks.append(f"<p>{value}</p>")
    return "\n".join(blocks)


def main() -> None:
    chrome = shutil.which("chrome") or r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    html_path = ROOT / "docs" / "user_guide_print.html"
    html = """<!doctype html><html lang='ru'><head><meta charset='utf-8'>
<style>
@page { size: A4; margin: 18mm 16mm; }
body { font-family: Arial, sans-serif; color: #202124; line-height: 1.45; font-size: 11pt; }
h1 { color: #174a7e; font-size: 22pt; border-bottom: 2px solid #174a7e; padding-bottom: 6px; }
h2 { color: #174a7e; font-size: 16pt; margin-top: 20px; }
h3 { color: #315f86; font-size: 12.5pt; margin-top: 15px; }
pre { background: #f1f3f4; border-left: 4px solid #174a7e; padding: 9px; white-space: pre-wrap; font-family: Consolas, monospace; font-size: 9pt; }
code { background: #f1f3f4; padding: 1px 3px; font-family: Consolas, monospace; }
p { margin: 7px 0; } li { margin: 4px 0; }
</style></head><body>""" + markdown_to_html(SOURCE.read_text(encoding="utf-8")) + "</body></html>"
    html_path.write_text(html, encoding="utf-8")
    subprocess.run([
        chrome, "--headless", "--disable-gpu", "--no-pdf-header-footer",
        f"--print-to-pdf={OUTPUT}", html_path.as_uri(),
    ], check=True, timeout=90)
    print(OUTPUT)


if __name__ == "__main__":
    main()
