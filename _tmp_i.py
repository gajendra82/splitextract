from tests.test_swil_stacked_opbal_rcpt_oth import INLINE_11COL
from services import sales_statement_extractor as s
import traceback
# instrument
orig = s._parse_swil_stacked_opbal_rcpt_oth_statement
# read source around early returns
import inspect
src = inspect.getsource(orig)
print("len src", len(src))
# try calling internal collapse if any
for name in dir(s):
    if "inline" in name.lower() and "rcpt" in name.lower():
        print("fn", name)
    if "11" in name and "rcpt" in name.lower():
        print("fn", name)
for name in dir(s):
    if "retrn" in name.lower() and "rcpt" in name.lower():
        print("fn", name)
