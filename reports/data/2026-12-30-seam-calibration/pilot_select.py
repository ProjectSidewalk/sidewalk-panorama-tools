"""Seam calibration farm (#274, PR 277): per city, every id in refetch_log.csv (the known #274 pairs, recovered
or not), 500 random ids recorded 13312x6656 (genuine 13312 panos, the hard negatives) and 1000 random others.
Symlinks only; labels are decided later from the ledger's stored dims and the record."""
import csv, os, random, sys
city = sys.argv[1]; store = '/mnt/panostore/' + city; farm = '/home/ubuntu/seam-cal/farm/' + city
rng = random.Random(274)
rec = {}
with open('/home/ubuntu/recover-274/%s.worklist.csv' % city, newline='') as f:
    for r in csv.DictReader(f): rec[r['pano_id']] = (r['width'], r['height'])
logged = {}
lp = os.path.join(store, 'refetch_log.csv')
if os.path.isfile(lp):
    with open(lp, newline='') as f:
        for r in csv.DictReader(f): logged[r['pano_id']] = r['status']
g13 = sorted(p for p, d in rec.items() if d == ('13312', '6656') and p not in logged)
rest = sorted(p for p, d in rec.items() if d != ('13312', '6656') and p not in logged)
pick = [(p, 'refetch:' + s) for p, s in sorted(logged.items())]
pick += [(p, 'record13312') for p in rng.sample(g13, min(500, len(g13)))]
pick += [(p, 'random') for p in rng.sample(rest, min(1000, len(rest)))]
n = 0
with open('/home/ubuntu/seam-cal/%s.ids.csv' % city, 'w', newline='') as f:
    w = csv.writer(f); w.writerow(['pano_id', 'recorded_w', 'recorded_h', 'group'])
    for p, g in pick:
        src = os.path.join(store, p[:2], p + '.jpg')
        if not os.path.isfile(src): continue
        os.makedirs(os.path.join(farm, p[:2]), exist_ok=True)
        dst = os.path.join(farm, p[:2], p + '.jpg')
        if not os.path.lexists(dst): os.symlink(src, dst)
        w.writerow([p, rec.get(p, ('', ''))[0], rec.get(p, ('', ''))[1], g]); n += 1
print(city, 'linked', n, 'of', len(pick))
