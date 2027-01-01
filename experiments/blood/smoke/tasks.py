import os
from sqlery import job
@job
def add(a, b):
    print("ran in", os.getpid(), "parent", os.getppid())
    return a + b
@job
def bad():
    raise ValueError("on purpose")
