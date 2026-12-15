---
name: add-type-hints
description: Add type annotations and update the docstrings of all functions in a given Python file. Use when asked to annotate, type-hint, or document the functions of a file, e.g. "/add-type-hints src/odemis/util/fluo.py".
argument-hint: <filepath>
---

Add type annotation, and update the docstrings to all functions in $ARGUMENTS

If no file path was provided, ask the user for it before doing anything.

Follow the style rules from AGENTS.md:
- Type hints on all function parameters and return types (test case methods taking only `self` and returning None don't need them).
- Docstrings on all functions and classes, in reStructuredText field format: `:param name: description`, `:returns: description`, `:raises ExceptionType: description`.
- No type information in the docstrings when it is already in the type hints, and no other inline formatting markers (no backticks, no asterisks, no Markdown).
- Exception: never drop type information that the type hint cannot express. When the hint stops at `Any` (e.g. `dict[str, dict[str, Any]]`, `**kwargs: Any`), the docstring is the only place left for the inner types, so keep them (e.g. "channel (int): ...", "range ([float, float]): ..."). This typically concerns the sub-parameters of a dict argument (such as "axes") and the extra arguments passed via kwargs. Value constraints (e.g. ">= 0") are not covered by the hints either: keep them in the description.
- Code must remain valid for Python 3.10 and above (the built-in generics `list[int]` and the `X | None` union syntax can be used).
- Use `pathlib.Path` for file paths, unless interfacing with existing code using `os.path` strings.

Do not change the behaviour of the code. Keep existing, still-accurate docstring descriptions; only reformat and complete them.

Before finishing, review the diff for every type removed from a docstring, and check that the new type hint states it at least as precisely. If it does not, put the type back in the docstring.

When done, clean up with:
`autopep8 --in-place --select W291,W292,W293,W391 $ARGUMENTS`

Finally, check the Python 3.10 compatibility of the type hints with:
`mypy --python-version 3.10 $ARGUMENTS`

Show the mypy output to the user. Do not try to fix all the errors, as many can be false positives. Only fix the errors that are clearly caused by your changes (e.g. syntax not valid in Python 3.10), and mention the others briefly.
