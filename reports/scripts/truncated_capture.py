"""The #274 truncated-id capture, as run on the production host (zero requests to Google): on 2026-12-21, and
again on 2026-12-30 for columbus-oh and cdmx, whose live runs had not finished (columbus-oh) or not reached any
file (cdmx) the first time.

Run there, not here: it reads the store mount and the dry run's work-lists (~/recover-274/<city>.worklist.csv)
and imports downloaders.common from a checkout of this repo. Its outputs are committed under
reports/data/2026-12-21-truncated-panos/ids/ and reduced by truncated_panos.py.

    python3 truncated_capture.py <city>     # writes <city>.truncated.csv in the current directory

For each city the candidates are every id in the store's refetch_log.csv (the live run fetches only
candidates) plus every id recorded 16384x8192 whose stored header is 13312x6656 now. The log is read again
after the header scan and the union taken, because a live run in the same city recovers candidates (header now
16384) while the scan runs: columbus-oh's first capture missed 11 that way. On 2026-12-21 pittsburgh-pa, spgg and
cdmx were captured before that re-read was added, with no live run touching them, and each matched its dry-run count.
Writes <city>.truncated.csv: pano_id, status (refetch_log status at capture, blank if not yet fetched),
stored_mtime (UTC date of the stored file at capture).
"""
import csv, datetime, os, sys
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, '/home/ubuntu/seam-cal/repo')
from downloaders.common import jpeg_dimensions
city = sys.argv[1]; store = '/mnt/panostore/' + city
logged = {}
lp = os.path.join(store, 'refetch_log.csv')
if os.path.isfile(lp):
    with open(lp, newline='') as f:
        for r in csv.DictReader(f): logged[r['pano_id']] = r['status']
cands = dict(logged)
with open('/home/ubuntu/recover-274/%s.worklist.csv' % city, newline='') as f:
    todo = [r['pano_id'] for r in csv.DictReader(f)
            if r['pano_id'] not in cands and (r['width'], r['height']) == ('16384', '8192')]
def judge(p):
    path = os.path.join(store, p[:2], p + '.jpg')
    return p, os.path.isfile(path) and jpeg_dimensions(path) == (13312, 6656)
with ThreadPoolExecutor(8) as ex:
    for p, hit in ex.map(judge, todo):
        if hit: cands[p] = ''
# The live run may have recovered a candidate (header now 16384) between the first read of the log and the
# header scan: read the log again and take the union, with the latest status.
if os.path.isfile(lp):
    with open(lp, newline='') as f:
        for r in csv.DictReader(f): cands[r['pano_id']] = r['status']
with open(city + '.truncated.csv', 'w', newline='') as f:
    w = csv.writer(f, lineterminator='\n'); w.writerow(['pano_id', 'status', 'stored_mtime'])
    for p in sorted(cands):
        path = os.path.join(store, p[:2], p + '.jpg')
        m = datetime.datetime.fromtimestamp(os.stat(path).st_mtime, datetime.timezone.utc).date().isoformat() if os.path.exists(path) else ''
        w.writerow([p, cands[p], m])
print(city, len(cands), 'logged', len(logged))


