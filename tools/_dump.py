import sys; sys.path.insert(0,"tools")
import auto_collect as a, re
f=a.Fetcher()
def show(u,n,start):
    print("@@@",u)
    try: h=f.html(u)
    except Exception as e: print("  FAIL",type(e).__name__,str(e)[:200]); return
    L=a.to_lines(h); i=max([k for k,l in enumerate(L) if re.search(start,l.text)][:1] or [0])
    print("len",len(h),"lines",len(L),"from",i)
    for l in L[i:i+n]: print("  ",l.text[:170],l.links[:2])
show("https://www.kmu.ac.kr/uni/main/page.jsp?mnu_uid=3373",120,r"20\d\d\s*(학년도|년)")
show("https://www.kmu.ac.kr/uni/main/page.jsp?mnu_uid=144",40,r"번호|등록일|작성일")
show("https://www.yu.ac.kr/main/bachelor/bachelor-guide.do",25,r"번호|등록일|작성일")
show("https://www.yu.ac.kr/scholar/notice/notice.do",25,r"번호|등록일|작성일")
show("https://www.knu.ac.kr/wbbs/wbbs/user/yearSchedule/index.action?menu_idx=43",90,r"20\d\d")
show("https://www.knu.ac.kr/wbbs/wbbs/bbs/btin/stdList.action?menu_idx=42",45,r"번호|등록일|작성일")
