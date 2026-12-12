"""Remove credential values from recovery copies without editing the main YAML."""
import re

_FIELDS = {"api_key", "token", "password", "phone", "sms_code", "cookie",
           "authorization", "access_token", "secret"}
_FIELD = re.compile(r"""(?i)(?<!\w)["']?(?:%s)["']?\s*:""" % "|".join(sorted(_FIELDS)))
_ERROR = "无法安全备份配置，请检查 YAML 格式或在项目环境中保存"


def _protected(field, value):
    return not value or (field == "api_key" and value.startswith("dpapi:"))


def _simple_yaml(text):
    # The Tk frontends can run in a system Python without PyYAML. Only accept
    # unambiguous single-line fields there. Never fall back to a raw copy.
    output = []
    pending_indent = None
    for line in text.splitlines(keepends=True):
        if pending_indent is not None and line.strip() and not line.lstrip().startswith("#"):
            if len(line) - len(line.lstrip()) > pending_indent:
                raise ValueError(_ERROR)
            pending_indent = None
        if not _FIELD.search(line) or line.lstrip().startswith("#"):
            output.append(line)
            continue
        match = re.fullmatch(
            r"""(\s*(?:-\s+)?(\w+)\s*:\s*)("[^"\r\n]*"|'[^'\r\n]*'|[^\s#"'|>{}\[\]&*!]+)([ \t]*(?:#[^\r\n]*)?\r?\n?)""",
            line, re.IGNORECASE,
        )
        if not match or match[2].lower() not in _FIELDS:
            raise ValueError(_ERROR)
        pending_indent = match.start(2)
        value = match[3].strip("'\"")
        output.append(line if _protected(match[2].lower(), value) else match[1] + '""' + match[4])
    return "".join(output)


def scrub_backup(text):
    try:
        import yaml
    except ImportError:
        return _simple_yaml(text)
    edits = set()
    seen = set()

    def visit(node):
        if node is None or id(node) in seen:
            return
        seen.add(id(node))
        if isinstance(node, yaml.SequenceNode):
            for child in node.value:
                visit(child)
        elif isinstance(node, yaml.MappingNode):
            for key, child in node.value:
                field = str(key.value).lower()
                if field not in _FIELDS:
                    visit(child)
                elif not isinstance(child, yaml.ScalarNode):
                    raise ValueError(_ERROR)
                elif not _protected(field, child.value):
                    edits.add((child.start_mark.index, child.end_mark.index))

    try:
        visit(yaml.compose(text, Loader=yaml.SafeLoader))
        for start, end in sorted(edits, reverse=True):
            # Keep the line ending following a block scalar.
            original = text[start:end]
            text = text[:start] + '""' + original[len(original.rstrip()):] + text[end:]
        if edits:
            yaml.safe_load(text)
        return text
    except (yaml.YAMLError, RecursionError, ValueError):
        raise ValueError(_ERROR) from None
