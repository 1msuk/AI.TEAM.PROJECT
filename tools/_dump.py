import sys; sys.path.insert(0,"tools")
import auto_collect as a, re
f=a.Fetcher()
def show(u,n=60,start=None):
    print("@@@",u)
    try: h=f.html(u)
    except Exception as e: print("  FAIL",type(e).__name__,str(e)[:200]); return ""
    L=a.to_lines(h); i=0
    if start: i=next((k for k,l in enumerate(L) if re.search(start,l.text)),0)
    print("len",len(h),"lines",len(L),"from",i)
    for l in L[i:i+n]: print("  ",l.text[:150],l.links[:2])
    return h
h=f.html("https://www.yu.ac.kr/main/bachelor/calendar.do")
for sc in re.findall(r"<script[^>]*>(.*?)</script>",h,re.S):
    if re.search(r"preYear|articleNo|calendar",sc): print("SCRIPT",len(sc)); print(re.sub(r"\s+"," ",sc)[:3500])
print("SRC",[x for x in re.findall(r'<script[^>]*src="([^"]+)"',h) if re.search("cal|sched|board|ctrl",x,re.I)])
for m in re.finditer(r"ctrl\.(\w+)\s*=|data-ng-init=\"[^\"]+\"|ng-controller=\"[^\"]+\"",h): print("NG",m.group(0)[:200])
h=f.html("https://www.yu.ac.kr/main/index.do")
print("YUHREF",sorted(set(re.sub(r"articleNo=\d+","articleNo=N",x) for x in re.findall(r'href="([^"]*(?:articleNo|notice|board|news)[^"]*)"',h)))[:60])
H=show("https://www.kmu.ac.kr/page.jsp?mnu_uid=3373",40,"학사일정")
print("KMUJS",re.findall(r"""(?:url\s*:|fetch\(|iframe[^>]*src=)\s*["'][^"']+["']""",H)[:10])
H=show("https://www.kmu.ac.kr/",1)
print("KMUHREF",[ (re.sub(r"<[^>]+>|\s+"," ",t).strip()[:40],u) for u,t in re.findall(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>',H,re.S) if re.search("공지|학사|장학",t)][:40])
show("https://haksa.kmu.ac.kr/haksa/9158/subview.do",15,"휴학")
H=show("https://www.knu.ac.kr/wbbs/wbbs/user/yearSchedule/index.action?menu_idx=43",70,"20\\d\\d")
H=show("https://www.knu.ac.kr/wbbs/wbbs/bbs/btin/stdList.action?menu_idx=42",45,"작성")
show("https://www.cu.ac.kr/life/academic/calendar",60,"학사력")
show("https://www.kumoh.ac.kr/ko/schedule_reg.do",60,"학사일정")
