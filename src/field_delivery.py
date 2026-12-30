from field_sources import HOME, stamp


def visible_assets(m):
    """Keep the exact same-day visible composite and its processing note with the field data."""
    color = m['request']['color']
    if color['kind'] not in (2, 3):
        return []
    same = color.get('supplement') or color['scene']
    image = HOME / 'imagery' / (m['date'] + '_ms.tif')
    assets = [image, image.with_suffix('.json')]
    if same['date'] != m['date'] or same['input'] != stamp(assets):
        raise ValueError('对应的同日多光谱影像与成果记录不一致 ' + m['date'])
    return [(p, 'products/' + p.name, None) for p in assets]
