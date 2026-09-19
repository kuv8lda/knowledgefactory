#!/usr/bin/env python3
import os, sys, sqlite3, tempfile, shutil
from pathlib import Path

vivaldi = Path.home()/'.config'/'vivaldi'
profile = vivaldi/'Default'
if not profile.exists() or not (profile/'Cookies').exists():
    raise SystemExit('no vivaldi profile found at ~/.config/vivaldi/Default')

# copy db to avoid locking
src = profile/'Cookies'
dst = Path(tempfile.gettempdir())/'vf_cookies.db'
shutil.copy2(src, dst)

sql = """
SELECT host_key, name, value, is_encrypted, encrypted_value
FROM cookies
WHERE host_key LIKE '%youtube.com%' OR host_key LIKE '%google.com%'
"""
out = Path(tempfile.gettempdir())/'yt_cookies.txt'
conn = sqlite3.connect(dst)
cur = conn.cursor()
cur.execute(sql)
rows = cur.fetchall()
conn.close()

with open(out, 'w', encoding='utf-8') as f:
    f.write('# Netscape HTTP Cookie File\n')
    for row in rows:
        host, name, value, enc, encval = row
        if value:
            flag = 'TRUE' if host.startswith('.') else 'FALSE'
            f.write(f'{host}\t{flag}\t/\tFALSE\t0\t{name}\t{value}\n')
        elif encval:
            flag = 'TRUE' if host.startswith('.') else 'FALSE'
            val = encval.hex()
            f.write(f'{host}\t{flag}\t/\tFALSE\t0\t{name}\t{val}\n')

print(out)
