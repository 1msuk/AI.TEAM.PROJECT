import sys; sys.path.insert(0,"tools")
import auto_collect as a, re
f=a.Fetcher()
def show(u,pat,n=25,before=0):
    print("@@@",u)
    try: h=f.html(u)
    except Exception as e: print("  FAIL",type(e).__name__,str(e)[:200]); return ""
    L=a.to_lines(h); i=next((k for k,l in enumerate(L) if re.search(pat,l.text)),0); i=max(0,i-before)
    print("len",len(h),"lines",len(L),"from",i)
    for l in L[i:i+n]: print("  ",l.text[:200],l.links[:2])
    return h
h=show("https://www.knu.ac.kr/wbbs/wbbs/bbs/btin/stdList.action?menu_idx=42",r"20\d\d[./-]\d\d[./-]\d\d",30,3)
print("KNUFN",re.findall(r"function\s+(?:do|fn|go)\w*\([^)]*\)\s*\{.{0,300}",h,re.S)[:5]); print("KNUFORM",re.findall(r"<form[^>]*>",h)[:5])
h=show("https://www.kmu.ac.kr/uni/main/page.jsp?cmd=2&parm_bod_uid=272632&mnu_uid=144","작성자",20,4)
i=h.find("작성자"); print("KMUHTML",re.sub(r"\s+"," ",h[i:i+2500]))
show("https://www.yu.ac.kr/main/bachelor/bachelor-guide.do?mode=view&articleNo=233155356","전부",25)
