import os, hsemotion
pkg = os.path.dirname(hsemotion.__file__)
print("package contents:")
for r,d,fs in os.walk(pkg):
    for f in fs:
        p = os.path.join(r,f); print(f"  {os.path.getsize(p):>10}  {p}")

# Read full facial_emotions.py
print("\n--- full facial_emotions.py ---")
with open(os.path.join(pkg, "facial_emotions.py")) as f:
    print(f.read())
