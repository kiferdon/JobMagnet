"""Split generated Telegram HTML without breaking tags, entities or links."""

import re

TOKEN = re.compile(
    r'<a\s+href="[^"]*">.*?</a>|</?[bi]>|&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);|.', re.S
)


def utf16_size(text):
    return len(text.encode("utf-16-le")) // 2


def split_html_notification(body, max_utf16_units=4000):
    """Use a conservative serialized budget, including balanced formatting tags."""
    if type(max_utf16_units) is not int or not 32 <= max_utf16_units <= 4000:
        raise ValueError("invalid Telegram HTML part limit")
    parts, current, stack = [], "", []

    def closing(tags):
        return "".join(f"</{tag}>" for tag in reversed(tags))

    tokens = iter(TOKEN.findall(body))
    pending = []
    while pending or (token := next(tokens, None)) is not None:
        if pending:
            token = pending.pop()
        if token.startswith('<a href="'):
            wrappers = "".join(f"<{tag}>" for tag in stack) + closing(stack)
            if utf16_size(token + wrappers) > max_utf16_units:
                # A source URL/name must not make the entire durable alert fail.
                label = token[token.index(">") + 1 : -4]
                pending.extend(reversed(TOKEN.findall(label)))
                continue
        after = stack[:]
        if token in {"<b>", "<i>"}:
            after.append(token[1:-1])
        elif token in {"</b>", "</i>"}:
            if not after or after.pop() != token[2:-1]:
                raise ValueError("unbalanced generated Telegram HTML")
        if utf16_size(current + token + closing(after)) > max_utf16_units:
            parts.append(current + closing(stack))
            current = "".join(f"<{tag}>" for tag in stack)
        if utf16_size(current + token + closing(after)) > max_utf16_units:
            raise ValueError("generated HTML token exceeds the part limit")
        current += token
        stack = after
    if stack:
        raise ValueError("unbalanced generated Telegram HTML")
    if current:
        parts.append(current)
    return parts
