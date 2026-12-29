"""Choose a phone once from observations; the selected node owns admission and locks."""
from urllib.parse import quote, unquote
import time

from device_scope import conflicts, device_access, serial_from_argv
import fleet_health


def phones(node_id, name, snapshot, connected):
    """A phone is connected when its computer's link is up and the newest reading has it online; otherwise it is offline,
    with `last_seen` the last reading that had it online (None when none did)."""
    fleet, queue = snapshot.get('fleet') or {}, snapshot.get('queue') or {}
    scopes = (queue.get('lease') or {}).get('device_scopes') or {}
    last_seen = fleet.get('last_seen') or {}
    norm_last_seen = {}
    if isinstance(last_seen, dict):
        for k, ts in last_seen.items():
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                nk = fleet_health.normalize_serial(k)
                if nk and (nk not in norm_last_seen or float(ts) > norm_last_seen[nk]):
                    norm_last_seen[nk] = float(ts)
    observed = list(fleet.get('devices') or [])
    seen = {phone['serial'] for phone in observed}
    for registered in scopes.get('devices', []):
        if not seen.intersection(registered.get('aliases', [])):
            observed.append({'serial': registered['aliases'][0], 'model': None})

    def _own_seen(ph):
        val = ph.get('last_seen_at')
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        val = ph.get('last_seen')
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        return None

    # Group all alias observations by canonical device `reference` first so multi-alias devices
    # are strictly order-independent (`online` wins over offline, newest `last_seen` wins across aliases).
    grouped = {}
    for phone in observed:
        serial = phone['serial']
        registered = next((item for item in scopes.get('devices', [])
                           if serial == item['device_id'] or serial in item.get('aliases', [])), None)
        device_id = registered['device_id'] if registered else serial
        reference = node_id + '/' + quote(device_id, safe='')
        grouped.setdefault(reference, (registered, device_id, []))[2].append(phone)

    now = time.time()
    result = {}
    for reference, (registered, device_id, rows) in grouped.items():
        primary_alias = (registered.get('aliases') or [None])[0] if registered else None

        def _row_rank(ph):
            os_ts = _own_seen(ph)
            return (
                1 if ph.get('online') else 0,
                os_ts if os_ts is not None else -1.0,
                1 if primary_alias and ph.get('serial') == primary_alias else 0,
                str(ph.get('serial') or ''),
            )

        rep = max(rows, key=_row_rank)
        serial = rep['serial']
        aliases = registered.get('aliases', []) if registered else [serial]
        any_online = any(bool(ph.get('online')) for ph in rows)
        present = connected and any_online
        declared = {'scope': 'device', 'binding': {'device_id': device_id, 'serial': serial}}
        queued = any(conflicts(declared, row['device_scope']) for row in queue.get('items', []))
        free = (present and not fleet.get('stale', True) and not queued and registered is not None
                and registered.get('status') == 'clear' and (scopes.get('global') or {}).get('status') == 'clear')

        seen_candidates = [_own_seen(ph) for ph in rows]
        all_aliases = {*(ph['serial'] for ph in rows), *aliases}
        for alias in all_aliases:
            if alias in last_seen and isinstance(last_seen[alias], (int, float)) and not isinstance(last_seen[alias], bool):
                seen_candidates.append(float(last_seen[alias]))
            na = fleet_health.normalize_serial(alias)
            if na in norm_last_seen:
                seen_candidates.append(norm_last_seen[na])
        seen_at = fleet_health.latest_seen_at(*seen_candidates)
        model_val = rep.get('model') or next((ph.get('model') for ph in sorted(rows, key=_row_rank, reverse=True) if ph.get('model')), None)
        hw = fleet_health.describe_device_model(model_val or device_id)
        is_retired = fleet_health.is_device_retired(online=present, seen_at=seen_at, now=now)
        result[reference] = {'ref': reference, 'node_id': node_id, 'node_name': name,
            'device_id': device_id, 'serial': serial, 'aliases': aliases,
            'model': model_val,
            **({'market_name': hw['market_name'], 'soc': hw['soc'], 'gpu': hw['gpu'],
                'display_model': hw['display_model']} if hw else {}),
            'connected': present, 'idle': free, 'retired': is_retired,
            'last_seen': seen_at,
            'device_binding': ({'schema': 'phonefarm/device-binding@1', 'registry_revision': scopes['registry_revision'],
                                'device_id': device_id, 'serial': serial}
                               if registered else None),
            'online': present, 'root': rep.get('root'), 'os': rep.get('os'),
            'platform': rep.get('platform'), 'layers': rep.get('layers', []),
            'remote_actions': (((snapshot.get('remote') or {}).get('capabilities') or {}).get('actions', [])
                               if rep.get('transport') == 'adb' else []),
            'sampled_at': fleet.get('sampled_at'), 'stale': fleet.get('stale', True), 'observation': rep}
    return list(result.values())


def catalog(jobs):
    remote = getattr(getattr(jobs, 'remote_center', None), 'local', None)
    result = phones(jobs.node_id, 'local', {'fleet': jobs.fleet.snapshot(), 'queue': jobs.dispatch.snapshot(),
        'remote': {'capabilities': remote.capabilities() if remote else {}}}, True)
    for entry in jobs.directory.list():
        result.extend(phones(entry['node_id'], entry['name'], entry.get('snapshot') or {},
                             entry['connection']['status'] == 'ready'))
    return sorted(result, key=lambda item: item['ref'])


def select(jobs, request, *, infer_access=True):
    original = request['spec']
    node_id, request, phone = _select(jobs, request)
    spec = request['spec']
    if not infer_access or 'device_access' in original or device_access(original) != 'none':
        return node_id, request, phone
    # Only registered device IDs and aliases count, including phones on outbound-only nodes.
    # No fleet sampling or admission is needed to recognize an argv item.
    candidates = phones(jobs.node_id, 'local', {'queue': {'lease': jobs.leases.snapshot(refresh=True)}}, True)
    directory = getattr(jobs, 'directory', None)  # Standalone Jobs has only its local phones.
    for entry in directory.list() if directory is not None else []:
        candidates.extend(phones(entry['node_id'], entry['name'], entry.get('snapshot') or {},
                                 entry['connection']['status'] == 'ready'))
    matched = [item for arg in spec.get('argv', []) for item in candidates
               if item['device_binding'] and arg in (item['device_id'], *item['aliases'])
               and (phone is None and 'execution_node_id' not in original or item['node_id'] == node_id)]
    if not matched:
        return node_id, request, phone
    phone = phone or matched[0]
    resources = ['device:' + item['device_id'] for item in matched if item['node_id'] == phone['node_id']]
    spec = {**spec, 'device_access': 'write', 'resources': sorted(set(spec.get('resources', []) + resources))}
    return phone['node_id'], {**request, 'spec': spec}, phone


def _select(jobs, request):
    spec = dict(request['spec'])
    node_id = spec.pop('execution_node_id', jobs.node_id)
    model, reference = spec.pop('device_model', None), spec.pop('device_ref', None)
    requirements = request['research_devices']
    if reference is None and model is None and len(requirements) == 1 and '/' in requirements[0]:
        reference = requirements[0]
    if model is None and reference is None:
        return node_id, {**request, 'spec': spec}, None
    candidates = catalog(jobs)
    selected = [phone for phone in candidates if
                (model is None or phone['model'] == model) and
                (reference is None or reference in (phone['ref'], phone['device_id'], phone['serial'], *phone['aliases'])) and
                ('execution_node_id' not in request['spec'] or phone['node_id'] == node_id)]
    if not selected and reference is not None and model is None and '/' in reference:
        # An explicit node/raw-serial keeps the existing unregistered-device path.
        target, serial = reference.split('/', 1)
        nodes = {jobs.node_id, *(entry['node_id'] for entry in jobs.directory.list())}
        if target in nodes and ('execution_node_id' not in request['spec'] or target == node_id):
            serial = unquote(serial)
            selected = [{'ref': reference, 'node_id': target, 'device_id': serial, 'serial': serial,
                         'aliases': [serial], 'model': None, 'idle': False}]
    if model is None and len(selected) > 1:
        raise ValueError('phone reference is ambiguous; choose one: ' + ', '.join(phone['ref'] for phone in selected))
    if model is not None:
        selected = [phone for phone in selected if phone['connected']]
    if not selected:
        raise ValueError('no matching phone is currently available; candidates: ' + ', '.join(
            phone['ref'] + ' ' + str(phone['model']) + (' (offline)' if not phone['connected'] else '') for phone in candidates))
    phone = min(selected, key=lambda item: (not item['idle'], item['ref']))
    argv = [phone['serial'] if arg == '@serial' else arg for arg in spec.get('argv', [])]
    actual = serial_from_argv(argv)
    if actual is not None and actual not in (phone['serial'], *phone['aliases']):
        raise ValueError('command serial differs from the selected phone; pass @serial as a complete argument')
    spec['argv'] = argv
    spec['resources'] = sorted(set(spec.get('resources', []) + ['device:' + phone['device_id']]))
    return phone['node_id'], {'spec': spec, 'research_devices': []}, phone
