"""
Reprocess all zero-SV Rajiv Kumar statements on the portal.
Run: python otc_corrections/agm/RAJIV_KUMAR/reprocess_all.py
"""
import json, os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', '..'))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '..', '..', '.env'))
from audit.site import SiteClient

client = SiteClient(os.environ['GS_BASE_URL'], os.environ['GS_USERNAME'], os.environ['GS_PASSWORD'], timeout=60)
client.login()
print("Logged in OK")

base = os.path.dirname(__file__)
fix = json.load(open(os.path.join(base, 'fix_summary_2026-11.json'), 'r', encoding='utf-8'))
need_ids = fix['need_reprocess_ids']

print(f"Reprocessing {len(need_ids)} statements...")
done = 0
for sid in need_ids:
    try:
        client.reprocess(sid)
        done += 1
        print(f"  [{done}/{len(need_ids)}] Reprocessed {sid}")
    except Exception as e:
        print(f"  ERR {sid}: {e}")
    time.sleep(1)

print(f"\nDone: {done}/{len(need_ids)}")
print("Waiting 60s for portal processing...")
time.sleep(60)

improved = []
still_zero = []
for sid in need_ids:
    try:
        pj = client.statement_json(sid)
        sv = (pj.get('totals') or {}).get('sales_value', 0) or 0
        if sv > 0:
            improved.append({'id': sid, 'sv': sv})
            print(f"  {sid:>7} sv={sv:>10,.0f} IMPROVED")
        else:
            still_zero.append(sid)
    except:
        still_zero.append(sid)
    time.sleep(0.3)

print(f"\nImproved: {len(improved)}")
print(f"Still zero: {len(still_zero)}")
print(f"Total SV recovered: {sum(r['sv'] for r in improved):,.0f}")

fix['reprocess_batch_result'] = {
    'improved': improved,
    'still_zero': still_zero,
}
with open(os.path.join(base, 'fix_summary_2026-11.json'), 'w', encoding='utf-8') as f:
    json.dump(fix, f, indent=2, ensure_ascii=False)
print("Updated fix_summary_2026-11.json")
