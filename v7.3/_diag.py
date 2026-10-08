# -*- coding: utf-8 -*-
import io, tokenize

path = r"c:\Users\baby\Desktop\LimeFinance\v7.3\user\user.py"
data = open(path, "rb").read()
txt = data.decode("utf-8")
toks = list(tokenize.generate_tokens(io.StringIO(txt).readline))
print("total tokens:", len(toks))

triple = '"""'
for t in toks:
    if t.type == tokenize.STRING and triple in t.string:
        print("STR at line", t.start[0], "col", t.start[1], ":", repr(t.string[:60]))
