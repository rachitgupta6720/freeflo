"""Report a problem, request a feature, send feedback -- for free.

freeflo is free and open source, so there is no server of ours to send a
report to. Instead the report is put together HERE, shown to the person in
full, and only leaves the Mac when they choose to send it:

* a ``.zip`` (``report.md`` + scrubbed logs) saved in freeflo's logs folder
  (shown in Finder), for them to drag into the issue;
* a prefilled GitHub issue form opened in their browser (the repo's issue
  template, so its label applies for anyone; fields filled with the
  description, the environment and a short, scrubbed log excerpt);
* the same body on the clipboard, in case the browser drops it.

What is never in a report: dictated text, audio, vocabulary words, saved
prompts, the Google account, tokens or keys. The logs are written to hold
metadata only (see engine/logs.py); :func:`scrub` is a second line of defence
on top of that -- emails, home-folder paths, tokens and anything shaped like a
``text: "..."`` field are masked before a single line goes into a report, and so
are microphone names (they often carry a person's name, e.g. "Jane's AirPods").

Pure functions only (plus file reads/writes): app.py gathers the live values
and does the clipboard / browser / Finder side.
"""
import io
import os
import re
import sys
import time
import platform
import subprocess
import zipfile
from urllib.parse import quote, urlencode

REPO = 'rachitgupta6720/freeflo'
ISSUES_NEW_URL = 'https://github.com/%s/issues/new' % REPO

# GitHub (and some browsers) refuse very long URLs; stay well under 8 KB.
MAX_URL_CHARS = 7000
DESCRIPTION_MAX = 5000
CONTACT_MAX = 120
LOG_TAIL_LINES = 400        # per log, in the zip
LOG_MAX_CHARS = 200000      # per log, in the zip
ISSUE_LOG_LINES = 40        # log excerpt in the issue body (trimmed to fit)

# kind -> (heading, GitHub label, title prefix, issue template file)
KINDS = {
    'bug': ('Problem report', 'bug', '[Bug] ', 'bug_report.yml'),
    'feature': ('Feature request', 'enhancement', '[Feature] ', 'feature_request.yml'),
    'feedback': ('Feedback', 'feedback', '[Feedback] ', 'feedback.yml'),
}


def normalize_kind(kind):
    k = str(kind or '').strip().lower()
    if k in KINDS:
        return k
    if k in ('problem', 'bug report', 'report', 'issue'):
        return 'bug'
    if k in ('idea', 'feature request', 'request', 'enhancement'):
        return 'feature'
    return 'feedback'


# ----------------------------------------------------------------------
# Scrubbing
# ----------------------------------------------------------------------
_EMAIL = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}')
_USERS_PATH = re.compile(r'/Users/[^/\s\'"`:;,)\]}]+')
_URL_CREDS = re.compile(r'(\b[a-z][a-z0-9+.-]*://)[^/\s:@]+(?::[^/\s@]*)?@', re.I)
_BEARER = re.compile(r'\b(Bearer|Basic|token)\s+[A-Za-z0-9._~+/=-]{8,}', re.I)
_KEYVAL = re.compile(
    r'(["\']?\b(?:[A-Za-z_]*token|[A-Za-z_]*secret|api[_-]?key|apikey|password|passwd|'
    r'authorization|auth[_-]?code|dsn|session[_-]?id|cookie)\b["\']?\s*[:=]\s*)'
    r'(["\']?)([^\s"\'&,;}\]]+)', re.I)
_QUERY = re.compile(r'([?&](?:code|state|key|token|access_token|refresh_token|client_secret)=)[^&\s"\']+', re.I)
_GOOGLE = re.compile(r'\b(?:ya29\.[\w.-]+|1//[\w-]{10,}|GOCSPX-[\w-]+|AIza[\w-]{20,})')
_CLIENT_ID = re.compile(r'\b[\w-]+\.apps\.googleusercontent\.com\b')
_KNOWN_KEYS = re.compile(r'\b(?:phc_|phx_|sk-|ghp_|gho_|github_pat_|xox[abp]-)[A-Za-z0-9_-]{8,}')
_LONG_OPAQUE = re.compile(r'(?<![\w/.-])(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{32,}(?![\w/.-])')
# Anything that looks like a field carrying text ("text": "...", partial=...)
# is masked even though nothing in freeflo logs such a field.
_TEXT_FIELD = re.compile(
    r'(["\']?\b(?:text|partial|transcript|transcription|final_text|raw_text|utterance|'
    r'prompt|clipboard|heard|written|words?)\b["\']?\s*[:=]\s*)(["\'])(?:\\.|(?!\2).)*\2', re.I)

# Older helpers logged the input device by name ("mic live: Jane's AirPods @
# 48000 Hz"): keep everything but the name.
_MIC_NAME = re.compile(r'(\bmic live:[ \t]*)([^\n]*?)(?=[ \t]@[ \t]|[ \t]+x\d+(?:\.\d+)?[ \t]*$|$)',
                       re.M)


def scrub(text, home=None):
    """Mask personal or secret details in ``text`` (a log, a diagnostics
    blob). Safe to run more than once."""
    if not text:
        return ''
    s = str(text)
    home = home if home is not None else os.path.expanduser('~')
    if home and home not in ('/', '~') and len(home) > 1:
        s = s.replace(home, '~')
    s = _USERS_PATH.sub('~', s)
    s = _MIC_NAME.sub(r'\1<device>', s)
    s = _URL_CREDS.sub(r'\1<redacted>@', s)
    s = _TEXT_FIELD.sub(r'\1\2<text removed>\2', s)
    s = _QUERY.sub(r'\1<redacted>', s)
    s = _BEARER.sub(r'\1 <redacted>', s)
    s = _KEYVAL.sub(lambda m: m.group(1) + m.group(2) + '<redacted>', s)
    s = _GOOGLE.sub('<redacted>', s)
    s = _CLIENT_ID.sub('<client-id>', s)
    s = _KNOWN_KEYS.sub('<redacted>', s)
    s = _EMAIL.sub('<email>', s)
    s = _LONG_OPAQUE.sub('<redacted>', s)
    return s


# ----------------------------------------------------------------------
# Environment
# ----------------------------------------------------------------------
def _sysctl(name):
    try:
        out = subprocess.run(['/usr/sbin/sysctl', '-n', name], capture_output=True,
                             text=True, timeout=2)
        return out.stdout.strip() or None
    except Exception:
        return None


def chip():
    """'Apple M2 Pro', 'Intel(R) Core(TM) i7-...', or the architecture."""
    return _sysctl('machdep.cpu.brand_string') or platform.machine() or 'unknown'


def macos_version():
    try:
        v = platform.mac_ver()[0]
        return ('macOS ' + v) if v else sys.platform
    except Exception:
        return sys.platform


def environment(app_version, helper_version=None):
    """[(label, value)] describing this Mac and this freeflo -- no names, no
    serial numbers, no accounts."""
    return [
        ('freeflo', app_version or 'unknown'),
        ('macOS', macos_version().replace('macOS ', '')),
        ('Chip', chip()),
        ('Speech helper', helper_version or 'unknown'),
        ('Python', platform.python_version()),
        ('Build', 'app' if getattr(sys, 'frozen', False) else 'source'),
    ]


# ----------------------------------------------------------------------
# Logs
# ----------------------------------------------------------------------
def _tail_lines(path, lines, max_bytes):
    """The last ``lines`` lines of one file, reading at most ``max_bytes``
    from its end. [] when missing."""
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max_bytes)
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    out = data.decode('utf-8', errors='replace').splitlines()
    if start > 0 and out:
        out = out[1:]       # the first line was cut in the middle
    return out[-lines:] if lines else out


def read_tail(path, lines=LOG_TAIL_LINES, max_chars=LOG_MAX_CHARS, include_rotated=True):
    """The last ``lines`` lines of a log (topped up from ``path.1`` only when
    the current file is short), capped at ``max_chars``. '' when missing.
    Only the end of each file is read."""
    max_bytes = max_chars * 2
    out = _tail_lines(path, lines, max_bytes)
    if include_rotated and (not lines or len(out) < lines):
        need = (lines - len(out)) if lines else 0
        out = _tail_lines(path + '.1', need, max_bytes) + out
    text = '\n'.join(out)
    if len(text) > max_chars:
        text = text[-max_chars:]
        nl = text.find('\n')
        text = text[nl + 1:] if nl >= 0 else text
    return text


# ----------------------------------------------------------------------
# The report
# ----------------------------------------------------------------------
def _clean_user_text(value, limit):
    s = str(value or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    return s[:limit]


def make_title(kind, description):
    prefix = KINDS[normalize_kind(kind)][2]
    first = ''
    for line in str(description or '').splitlines():
        if line.strip():
            first = ' '.join(line.split())
            break
    if len(first) > 70:
        first = first[:69].rstrip() + '…'
    return prefix + (first or KINDS[normalize_kind(kind)][0])


def _table(rows):
    return '\n'.join('- **%s:** %s' % (k, v) for k, v in rows)


def build_report(kind, description, contact='', include_logs=True, environment_rows=None,
                 settings_rows=None, diagnostics='', log_paths=None, home=None,
                 tail_lines=LOG_TAIL_LINES, now=None):
    """Everything that may be shared, already scrubbed.

    Returns a dict: kind, title, label, description, contact, environment,
    settings (lists of (label, value)), diagnostics (str), logs
    ({name: scrubbed text}) and report_md (the report.md for the zip).
    Logs are read only when ``include_logs`` is true and the kind is 'bug'.
    """
    kind = normalize_kind(kind)
    heading, label, _, _ = KINDS[kind]
    description = _clean_user_text(description, DESCRIPTION_MAX)
    contact = ' '.join(_clean_user_text(contact, CONTACT_MAX).split())
    env = [(str(k), scrub(str(v), home)) for k, v in (environment_rows or [])]
    settings = [(str(k), scrub(str(v), home)) for k, v in (settings_rows or [])]
    with_logs = bool(include_logs) and kind == 'bug'
    logs = {}
    diag = ''
    if with_logs:
        diag = scrub(diagnostics or '', home)
        for name, path in (log_paths or {}).items():
            body = read_tail(path, lines=tail_lines)
            if body:
                logs[name] = scrub(body, home)
    stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now or time.time()))
    md = ['# freeflo %s' % heading.lower(), '', 'Created %s.' % stamp, '',
          '## Description', '', description or '(none)', '']
    if contact:
        md += ['## Contact', '', contact, '']
    md += ['## Environment', '', _table(env) or '(unknown)', '']
    if settings:
        md += ['## Settings', '', _table(settings), '']
    if with_logs:
        md += ['## Diagnostics', '', '```text', diag or '(none)', '```', '']
        md += ['## Logs', '', 'Attached as files: %s.' % (', '.join(sorted(logs)) or 'none found'), '']
    md += ['---', 'No dictated text, audio, vocabulary or account details are included. '
           'Emails, home-folder paths and keys in the logs are masked.', '']
    return {
        'kind': kind, 'label': label, 'title': make_title(kind, description),
        'description': description, 'contact': contact,
        'environment': env, 'settings': settings, 'diagnostics': diag,
        'logs': logs, 'with_logs': with_logs, 'report_md': '\n'.join(md),
    }


_FOOTER = '<sub>Sent from freeflo. No dictated text or audio is included.</sub>'


def _zip_note(zip_name, zip_dir=None):
    where = ('freeflo opened the folder that holds it: `%s`' % zip_dir if zip_dir
             else 'freeflo opened the folder that holds it')
    return ('**Full report:** please drag `%s` (%s) into this box before submitting.'
            % (zip_name, where))


def _issue_body(report, log_lines, zip_name, settings=True, description=None, zip_dir=None):
    """The issue as one markdown text: what goes on the clipboard and in the
    preview."""
    desc = report['description'] if description is None else description
    parts = ['### What happened' if report['kind'] == 'bug' else '### Description', '',
             desc or '(none)', '']
    if report['contact']:
        parts += ['### Contact', '', report['contact'], '']
    parts += ['### Environment', '', _table(report['environment']) or '(unknown)', '']
    if settings and report['settings']:
        parts += ['<details><summary>Settings</summary>', '', _table(report['settings']), '', '</details>', '']
    if report['with_logs']:
        if log_lines:
            parts += ['<details><summary>Recent log lines</summary>', '', '```text']
            parts += log_lines
            parts += ['```', '', '</details>', '']
        if zip_name:
            parts += [_zip_note(zip_name, zip_dir), '']
    parts += [_FOOTER]
    return '\n'.join(parts)


def _issue_fields(report, log_lines, zip_name, settings=True, description=None, zip_dir=None):
    """[(field id, value)] for the repo's issue form (.github/ISSUE_TEMPLATE/
    KINDS[kind][3]). Issue forms ignore ``body``; each field is prefilled by
    its id instead."""
    desc = report['description'] if description is None else description
    desc = desc or '(none)'
    if report['kind'] == 'bug':
        first = [desc]
        if report['with_logs'] and zip_name:
            first += ['', _zip_note(zip_name, zip_dir)]
        first += ['', _FOOTER]
        env = _table(report['environment']) or '(unknown)'
        if settings and report['settings']:
            env += '\n\n<details><summary>Settings</summary>\n\n%s\n\n</details>' % (
                _table(report['settings']))
        fields = [('what-happened', '\n'.join(first)), ('environment', env)]
        if report['with_logs'] and log_lines:
            fields.append(('logs', '\n'.join(log_lines)))
    else:
        # feature_request.yml / feedback.yml have no environment field.
        env = _table(report['environment'])
        text = desc + ('\n\n' + env if env else '') + '\n\n' + _FOOTER
        fields = [('description', text)]
    if report['contact']:
        fields.append(('contact', report['contact']))
    return fields


def issue_url_for(report, fields):
    """A new-issue link that opens the kind's issue form. GitHub applies the
    form's own label for every reporter; ``labels=`` only works for people
    who can label issues in the repo, so it is a bonus, not the mechanism."""
    kind = report['kind']
    params = [('template', KINDS[kind][3]), ('title', report['title']),
              ('labels', KINDS[kind][1])]
    params += list(fields)
    return ISSUES_NEW_URL + '?' + urlencode(params, quote_via=quote)


def _issue_log_tail(report):
    if report['with_logs'] and report['logs'].get('freeflo.log'):
        return report['logs']['freeflo.log'].splitlines()[-ISSUE_LOG_LINES:]
    return []


def issue_link(report, zip_name=None, max_chars=MAX_URL_CHARS, zip_dir=None):
    """(url, body): a prefilled issue-form link that stays under
    ``max_chars``, and the same content as one markdown text. The log
    excerpt is trimmed first, then the settings, then the description (the
    full text is on the clipboard and in the zip)."""
    tail = [ln[:300] for ln in _issue_log_tail(report)]
    settings = True
    full = report['description']
    keep = len(full)
    while True:
        desc = full if keep >= len(full) else full[:keep].rstrip() + '… (full text on your clipboard)'
        kw = dict(settings=settings, description=desc, zip_dir=zip_dir)
        url = issue_url_for(report, _issue_fields(report, tail, zip_name, **kw))
        if len(url) <= max_chars:
            return url, _issue_body(report, tail, zip_name, **kw)
        if tail:
            tail = tail[max(1, len(tail) // 4):] if len(tail) > 4 else tail[1:]
        elif settings and report['settings']:
            settings = False
        elif keep > 200:
            keep = max(200, int(keep * 0.7)) if keep > 286 else 200
        else:
            # Nothing left to trim sensibly: send just the title; the body
            # is on the clipboard.
            body = 'The details are on your clipboard: paste them here.'
            first = 'what-happened' if report['kind'] == 'bug' else 'description'
            return issue_url_for(report, [(first, body)]), body


def full_body(report, zip_name=None, zip_dir=None):
    """The untrimmed issue body (what goes on the clipboard)."""
    return _issue_body(report, _issue_log_tail(report), zip_name, zip_dir=zip_dir)


def zip_name_for(now=None):
    return time.strftime('freeflo-report-%Y%m%d-%H%M%S.zip', time.localtime(now or time.time()))


def preview_text(report, zip_name=None):
    """Exactly what would be shared, for the person to read first."""
    out = ['GitHub issue (public)', '=====================', '',
           'Title: ' + report['title'], 'Label: ' + report['label'], '',
           full_body(report, zip_name)]
    if report['with_logs'] and zip_name:
        out += ['', '', 'File saved for you to attach: ' + zip_name,
                '=' * (31 + len(zip_name)), '', '--- report.md ---', report['report_md']]
        for name in sorted(report['logs']):
            out += ['', '--- logs/%s ---' % name, report['logs'][name]]
    return '\n'.join(out)


def _logs_reports_dir():
    try:
        from engine import logs as _logs
        base = _logs.log_dir()
    except Exception:
        base = os.path.expanduser('~/Library/Logs/freeflo')
    return os.path.join(base, 'reports')


def report_dirs():
    """Where the zip may go, in order of preference: FREEFLO_REPORT_DIR, or
    (a run with its own FREEFLO_DATA_DIR: tests, development) that folder's
    ``reports``; otherwise freeflo's logs folder, then Downloads. The temp
    folder is always the last resort. The logs folder comes first because
    macOS asks for permission before an app may write to the Desktop or
    Downloads, and a permission check (os.access) cannot tell in advance."""
    import tempfile
    env = os.environ.get('FREEFLO_REPORT_DIR')
    if env:
        dirs = [env]
    elif os.environ.get('FREEFLO_DATA_DIR'):
        dirs = [os.path.join(os.environ['FREEFLO_DATA_DIR'], 'reports')]
    else:
        dirs = [_logs_reports_dir(), os.path.join(os.path.expanduser('~'), 'Downloads')]
    tmp = tempfile.gettempdir()
    if tmp not in dirs:
        dirs.append(tmp)
    return dirs


def report_dir():
    """The preferred folder for the zip (see :func:`report_dirs`)."""
    return report_dirs()[0]


def write_zip(report, dest_dir=None, name=None):
    """Write report.md + logs/<name> into a zip; returns its path. When a
    folder cannot be written (missing permission, full disk), the next one
    in :func:`report_dirs` is tried."""
    import tempfile
    dirs = [dest_dir] if dest_dir else report_dirs()
    if tempfile.gettempdir() not in dirs:
        dirs.append(tempfile.gettempdir())
    name = name or zip_name_for()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('report.md', report['report_md'])
        for log_name, body in sorted(report['logs'].items()):
            z.writestr('logs/' + log_name, body)
    data = buf.getvalue()
    error = None
    for d in dirs:
        path = os.path.join(d, name)
        tmp = path + '.part'
        try:
            os.makedirs(d, exist_ok=True)
            with open(tmp, 'wb') as f:
                f.write(data)
            os.replace(tmp, path)
            return path
        except OSError as e:
            error = e
            try:
                os.remove(tmp)
            except OSError:
                pass
    raise error
