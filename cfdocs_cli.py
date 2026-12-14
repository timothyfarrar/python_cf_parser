import os
import re
import json
import argparse
import xml.etree.ElementTree as ET
import requests
bs4_imported = True
try:
    from bs4 import BeautifulSoup
except ImportError:
    br4_imported = False
from requests.auth import HTTPBasicAuth

INLINE_SCOPE_REGEX = re.compile(r'\b(url|form)\.([a-zA-Z0-9_]+)\b', re.IGNORECASE)
SCRIPT_FUNC_REGEX = re.compile(
    r'\b(public|private|remote|package)?\s*([a-zA-Z0-9_.]*)\s*function\s*([a-zA-Z0-9_]+)\s*\(([^)]*)\)',
    re.IGNORECASE
)
SCRIPT_PARAM_REGEX = re.compile(r'\bparam\s*([^;]+);', re.IGNORECASE)
CREATE_OBJ_REGEX = re.compile(
    r'createObject\s*\(\*s["\']component["\']\s*,\s*["\']([^"\']+)["\']\s*\)',
    re.IGNORECASE)
hello = "oh"