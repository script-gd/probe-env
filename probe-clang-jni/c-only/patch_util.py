"""Small strict source-specialization helpers for pinned LLVM 20.1.8.

The replacement is a *read* of a constant unsigned static member function,
not a modification of the underlying LangOptions bitfield declarations, ABI,
constructors, TableGen option marshalling or serialized format. Callers choose
specific source directories, flags and receiver names.
"""
from __future__ import annotations
from collections import Counter
from pathlib import Path
import re

# Lexical masking keeps byte positions, but excludes comments and literals.
# Includes C++ raw-string delimiter pattern and common escaped quotes. Matches
# not found in this mask must not be transformed.
_NON_CODE = re.compile(
    r'//[^\n]*(?:\\\n[^\n]*)*'
    r'|/\*.*?\*/'
    r'|(?:u8|u|U|L)?R"(?P<rawdelim>[^\s()\\]{0,16})\(.*?\)(?P=rawdelim)"'
    r'|(?:u8|u|U|L)?"(?:\\.|[^"\\])*"'
    r"|(?<![\w])(?:u8|u|U|L)?'(?:\\.|[^'\\\n])*'",
    re.DOTALL
)
def mask_cpp(s:str)->str:
    def sub(m):
        return ''.join('\n' if c=='\n' else ' ' for c in m[0])
    return _NON_CODE.sub(sub,s)

def once(text:str, old:str, new:str, path:Path|str='')->str:
    n=text.count(old)
    if n!=1:
        raise ValueError(f'{path}: expected exactly one anchor, found {n}: {old[:160]!r}')
    return text.replace(old,new,1)

def read_specialize(text:str, fields:tuple[str,...]|list[str],
                    helper:str, receivers:tuple[str,...]|list[str]=('getLangOpts()', 'LangOpts', 'LOpts'),
                    *, path:Path|str=''):
    """Rewrite reads of selected fields on named LangOptions receivers.

    Receiver is the suffix of an expression and is untouched; e.g.
    AST.getLangOpts().CPlusPlus -> AST.getLangOpts().gdccCxxDisabled().
    Return new text, a counter of changed field names and skipped write/
    address-of contexts (for caller to audit). An address-of is not a valid
    bitfield operation but avoid classifying it as a read.
    """
    mask=mask_cpp(text)
    receiver_rx=[]
    for a in receivers:
        if a.endswith('()'):
            receiver_rx.append(re.escape(a[:-2])+r'\s*\(\s*\)')
        else:
            receiver_rx.append(re.escape(a)+r'\b')
    flds='|'.join(map(re.escape,sorted(fields,key=len,reverse=True)))
    rx=re.compile(r'\b(?:'+'|'.join(receiver_rx)+r')\s*(?:\.|->)\s*(?P<field>'+flds+r')\b')
    replacements=[]
    counts=Counter()
    skipped=[]
    for m in rx.finditer(mask):
        start,end=m.span('field')
        # Assignment operators (plain, compound), pre/post increments and
        # direct address-of. '==' is comparison, not assignment.
        after=mask[end:].lstrip()
        before=mask[max(0,m.start()-30):m.start()]
        if re.match(r'^(?:=(?!=)|(?:[+\-*/%&|^]|<<|>>)=|\+\+|--)',after) or re.search(r'(?:\+\+|--|(?<!&)&(?!&))\s*$', before):
            line=text.count('\n',0,start)+1
            skipped.append({'path':str(path),'line':line,'field':m['field'],'text':text.splitlines()[line-1].strip()})
            continue
        replacements.append((start,end,helper+'()'))
        counts[m['field']]+=1
    for start,end,new in reversed(replacements):
        text=text[:start]+new+text[end:]
    return text,counts,skipped

def inject_helper(text:str, helper:str, anchor:str)->str:
    addition=f'  static constexpr unsigned {helper}() {{ return 0u; }}\n\n'
    return once(text,anchor,addition+anchor,'LangOptions.h')
