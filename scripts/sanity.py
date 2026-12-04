"""Stop the nightly update if the new data look broken (empty or much smaller than last night)."""
import json, sys, os
new = json.load(open(sys.argv[1], encoding='utf-8'))['meta']['count']
print('records now', new)
if new < 50000:
    sys.exit('Too few records: the download is probably broken. Keeping last night\'s site.')
if len(sys.argv) > 2 and os.path.exists(sys.argv[2]):
    old = json.load(open(sys.argv[2], encoding='utf-8'))['meta']['count']
    print('records last night', old)
    if new < old * 0.95:
        sys.exit('Record count fell by more than 5 percent. Keeping last night\'s site.')
