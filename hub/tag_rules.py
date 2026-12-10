"""Shared keyword normalization; empty search results do not imply invalid tags."""
import unicodedata


def normalize_tag(value):
    if not isinstance(value, str):
        raise ValueError('tag 必须是字符串')
    value = unicodedata.normalize('NFKC', value)
    if any(unicodedata.category(c).startswith('C') for c in value):
        raise ValueError('tag 不能包含控制字符')
    value = ' '.join(value.split())
    if not value or len(value) > 40:
        raise ValueError('tag 必须为 1～40 个字符')
    return value


def split_tags(value):
    # Spaces belong to keywords (e.g. "pokemon card"), commas separate keywords.
    return list(dict.fromkeys(normalize_tag(t) for t in
                value.replace('，', ',').replace('、', ',').split(',') if t.strip()))
