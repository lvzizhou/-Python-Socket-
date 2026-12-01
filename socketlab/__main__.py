import argparse
import json
from pathlib import Path
from .core import Lab,SCENARIOS

def main():
    parser=argparse.ArgumentParser(description="SocketLab V3：文件传输、任务诊断与自动恢复")
    parser.add_argument("--port",type=int,default=8090,help="本机网页端口")
    parser.add_argument("--data",default=str(Path(__file__).resolve().parents[1]/"runtime"))
    parser.add_argument("--no-browser",action="store_true")
    parser.add_argument("--batch",action="store_true")
    args=parser.parse_args()
    if args.batch:
        lab=Lab();target=Path("results");target.mkdir(exist_ok=True)
        try:
            runs=[lab.run(mode) for mode in SCENARIOS]
            (target/"batch.json").write_text(json.dumps(runs,ensure_ascii=False,indent=2),encoding="utf-8")
            print(json.dumps([{ "scenario":r["scenario"],"findings":r["findings"]} for r in runs],ensure_ascii=False,indent=2))
        finally:lab.stop()
    else:
        from .web import serve
        serve(args.port,args.data,not args.no_browser)

if __name__=="__main__":main()
