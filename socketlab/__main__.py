import argparse
import json
import getpass
from pathlib import Path
from .core import Lab,SCENARIOS
from .transfer import Catalog,FileService

def main():
    parser=argparse.ArgumentParser(description="SocketLab V2：真实文件传输与网络诊断")
    parser.add_argument("--port",type=int,default=8090,help="本机网页端口")
    parser.add_argument("--data",default=str(Path(__file__).resolve().parents[1]/"runtime"))
    parser.add_argument("--no-browser",action="store_true")
    parser.add_argument("--batch",action="store_true")
    parser.add_argument("--server",action="store_true",help="只启动文件服务端，无浏览器")
    parser.add_argument("--bind",default="127.0.0.1",choices=["127.0.0.1","0.0.0.0"])
    parser.add_argument("--file-port",type=int,default=19100)
    parser.add_argument("--share",help="服务端导入的真实文件")
    args=parser.parse_args()
    if args.batch:
        lab=Lab();target=Path("results");target.mkdir(exist_ok=True)
        try:
            runs=[lab.run(mode) for mode in SCENARIOS]
            (target/"batch.json").write_text(json.dumps(runs,ensure_ascii=False,indent=2),encoding="utf-8")
            print(json.dumps([{ "scenario":r["scenario"],"findings":r["findings"]} for r in runs],ensure_ascii=False,indent=2))
        finally:lab.stop()
    elif args.server:
        catalog=Catalog(Path(args.data)/"shared")
        if args.share:print("已共享：",catalog.import_file(args.share)["name"])
        token=getpass.getpass("设置访问口令（至少 8 字符，不回显）：")
        service=FileService(catalog,args.bind,args.file_port,token)
        print("文件服务监听",service.address,"；Ctrl+C 停止。局域网传输未加密，请只在可信网络使用。")
        import threading
        try:threading.Event().wait()
        except KeyboardInterrupt:pass
        finally:service.close()
    else:
        from .web import serve
        serve(args.port,args.data,not args.no_browser)

if __name__=="__main__":main()
