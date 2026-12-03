"""Shared OCR helpers for online room errors and identical-ROI page headers."""
import re


def has_modal_overlay(frame):
    """Fast pixel pre-check for BanG Dream's centered white modal dialogs.

    All recorded disconnect, fatal and room-exit dialogs are centered white
    modals (>90% bright pixels and a structured dialog box). Degenerate or
    non-image frames always return True so stub tests and blank transitions
    cannot bypass error checks.
    """
    import numpy as np
    from notifications import dialog_box

    if not isinstance(frame, np.ndarray) or frame.shape[:2] != (720, 1280):
        return True
    if int(frame.max()) == 0:
        return True
    # 0.85 separates white modal bodies (>=0.90) from bright roulette cards (~0.74).
    if float(np.mean(np.all(frame[260:385, 350:930] > 220, axis=2))) > .85:
        return True
    return dialog_box(frame) is not None


def _shared_ocr_group(context, names):
    get_node_data = getattr(context, 'get_node_data', None)
    if not callable(get_node_data):
        return None
    nodes = [get_node_data(name) for name in names]
    if not all(isinstance(node, dict) and node.get('enabled', True) and not node.get('inverse', False)
               and node.get('recognition', {}).get('type') == 'OCR' for node in nodes):
        return None
    params = [node['recognition']['param'] for node in nodes]
    shared = [{k: v for k, v in p.items() if k != 'expected'} for p in params]
    patterns = [p.get('expected') if isinstance(p.get('expected'), list)
                else ([p['expected']] if p.get('expected') else [])
                for p in params]
    if (all(item == shared[0] for item in shared[1:]) and params[0].get('index', 0) == 0
            and all(patterns)):
        return patterns
    return None


def match_shared_ocr_node(context, recognize, names, target):
    """Check target using one merged OCR pass when all names share the same ROI."""
    patterns = _shared_ocr_group(context, names)
    if patterns is None:
        return recognize(target)
    merged = [pattern for group in patterns for pattern in group]
    result = recognize(names[0], expected=merged)
    if not result:
        return None
    hits = getattr(result, 'filtered_results', None) or []
    target_patterns = patterns[names.index(target)]
    for hit in hits:
        if any(re.search(pattern, str(hit.text)) for pattern in target_patterns):
            return hit
    return None


def room_error(context, recognize, *, fatal_only=False):
    names=('OL_Fatal','OL_Disconnected')
    patterns=_shared_ocr_group(context,names)
    if patterns is not None:
        result=recognize(names[0],expected=patterns[0]+patterns[1])
        if result:
            fatal=next((hit for hit in result.filtered_results
                        if any(re.search(p,hit.text) for p in patterns[0])),None)
            if fatal:
                return names[0],str(fatal.text)
            if not fatal_only:
                return names[1],str(result.best_result.text)
        return None
    # Inactive snapshots previously checked only fatal errors. If the nodes
    # cannot share OCR, leave disconnect recognition until a caller needs it.
    for name in names[:1] if fatal_only else names:
        result=recognize(name)
        if result:
            return name,str(result.best_result.text)
    return None
