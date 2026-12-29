import sys; sys.path.insert(0,"tools")
import auto_collect as a, re, httpx
f=a.Fetcher()
U="""https://www.knu.ac.kr/wbbs/wbbs/user/yearSchedule/index.action?menu_idx=43
https://www.knu.ac.kr/wbbs/wbbs/bbs/btin/stdList.action?menu_idx=42
https://www.yu.ac.kr/main/bachelor/calendar.do
https://www.yu.ac.kr/main/index.do
https://scholar.yu.ac.kr/
https://www.daegu.ac.kr/schedule/detail?schedule_info_seq=1
https://www.cu.ac.kr/life/academic/calendar
https://www.kmu.ac.kr/page.jsp?mnu_uid=3373
https://haksa.kmu.ac.kr/
https://www.kumoh.ac.kr/ko/schedule_reg.do""".split()
for u in U:
    print("@@@",u)
    try:
        h=f.html(u); L=a.to_lines(h,keep_menu="index.do" in u or u.endswith("kr/"))
        print("len",len(h),"lines",len(L))
        for l in L[:170]: print("  ",l.text[:130],[x for x in l.links if "학사" in x[0] or "장학" in x[0] or "더보기" in x[0] or "공지" in x[0] or len(L)<90][:3])
        for m in re.findall(r"""(?:url\s*:|fetch\(|action=|ajax\w*\()\s*["'][^"']+["']""",h)[:12]: print("  JS",m)
    except Exception as e: print("  FAIL",type(e).__name__,str(e)[:200])
