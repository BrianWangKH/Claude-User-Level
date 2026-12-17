"""The per-file step of the config inventory, pure: one tree file's text comes in, its findings go to the Scope. The file's
kind comes from its suffix: Python, shell and TypeScript (code), markdown (frontmatter), and every file's references."""
from inventory_python import pythonScan
from inventory_text import codeLines, frontmatter, references

CODE_SUFFIXES = {".py": "python", ".sh": "shell", ".ts": "ts", ".tsx": "ts"}


def scanFile(scope, rel, text, homeLabel):
	kind = CODE_SUFFIXES.get(rel.suffix)
	inTests = "tests" in rel.parts or rel.name.endswith((".test.ts", ".test.tsx"))
	if kind == "python":
		pythonScan(scope, rel, text, inTests)
	elif kind:
		codeLines(scope, rel, text, kind, inTests)
	elif rel.suffix == ".md":
		frontmatter(scope, rel, text)
	references(scope, rel, text, kind, homeLabel)
