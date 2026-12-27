"""Change values in a YAML file and leave the rest of its text as it is."""

from __future__ import annotations

from typing import Any

import yaml


def update_yaml(text: str, old: dict[str, Any], new: dict[str, Any]) -> str:
    """Return ``text``, which holds ``old``, changed to hold ``new``.

    Comments, order and formatting stay, except inside a list that changed. Text
    that cannot be edited in place, such as a value shared through an anchor, is
    written anew: that loses the comments, but never a setting.
    """
    if old == new:
        return text
    try:
        edited = _update(text, (), old, new)
        if yaml.safe_load(edited) == new:
            return edited
    except (yaml.YAMLError, LookupError):
        pass
    return yaml.safe_dump(new, sort_keys=False, allow_unicode=True)


def _update(text: str, path: tuple[str, ...], old: dict, new: dict) -> str:
    for key in [*old, *(k for k in new if k not in old)]:
        if key in old and key in new and old[key] == new[key]:
            continue
        here = (*path, key)
        if key not in new:
            text = _remove(text, here)
        elif _is_block_mapping(_find(text, here)[2]) and isinstance(new[key], dict) and new[key]:
            text = _update(text, here, old[key], new[key])
        else:
            text = _set(text, here, new[key])
    return text


def _find(text: str, path: tuple[str, ...]):
    """Return the mapping that holds the last key of ``path``, the key and its value."""
    parent = None
    key = None
    node = yaml.compose(text, Loader=yaml.SafeLoader)
    for name in path:
        parent = node
        entries = parent.value if parent else []
        key, node = next((e for e in entries if e[0].value == name), (None, None))
    return parent, key, node


def _is_block_mapping(node) -> bool:
    return isinstance(node, yaml.MappingNode) and not node.flow_style


def _end(node) -> int:
    """End of a value, without the comments that YAML counts to a block."""
    if isinstance(node, yaml.CollectionNode) and not node.flow_style:
        last = node.value[-1]
        return _end(last[1] if isinstance(last, tuple) else last)
    return node.end_mark.index


def _line_end(text: str, index: int) -> int:
    end = text.find("\n", index)
    return len(text) if end < 0 else end


def _inline(value: Any) -> str:
    return yaml.safe_dump(
        [value], default_flow_style=True, sort_keys=False, allow_unicode=True, width=float("inf")
    ).strip()[1:-1]


def _block(value: Any, column: int) -> str:
    if value and isinstance(value, dict):
        lines = [f"{_inline(k)}: {_inline(v)}" for k, v in value.items()]
    elif value and isinstance(value, list):
        lines = [f"- {_inline(v)}" for v in value]
    else:
        lines = [_inline(value)]
    return ("\n" + " " * column).join(lines)


def _set(text: str, path: tuple[str, ...], value: Any) -> str:
    parent, key, node = _find(text, path)
    if node is not None:
        start, end = node.start_mark, _end(node)
        if start.line != key.end_mark.line:
            shown = _block(value, start.column)
        else:
            shown = _inline(value)
        if start.index == key.end_mark.index + 1:  # "key:" without a value
            shown = " " + shown
        return text[: start.index] + shown + text[end:]

    column = parent.start_mark.column if parent else 0
    line = f"{' ' * column}{_inline(path[-1])}:"
    if value and isinstance(value, (dict, list)):
        line += "\n" + " " * (column + 2) + _block(value, column + 2)
    else:
        line += " " + _inline(value)
    if parent is None:
        return f"{text.rstrip()}\n{line}\n".lstrip("\n")
    end = _line_end(text, _end(parent))
    return f"{text[:end]}\n{line}{text[end:] or chr(10)}"


def _remove(text: str, path: tuple[str, ...]) -> str:
    _, key, node = _find(text, path)
    if key is None:
        raise LookupError(path)  # it comes from a merged mapping
    start = key.start_mark.index - key.start_mark.column
    return text[:start] + text[_line_end(text, _end(node)) + 1 :]
