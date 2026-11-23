import hashlib
import json
import socket
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from pathlib import Path
from http.server import ThreadingHTTPServer
from socketlab.transfer import Catalog,FileService,rpc,pull,push,digest
from socketlab.web import Manager,handler_for

class TransferTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.source=self.root/'真实文件.bin';self.source.write_bytes(bytes(range(251))*10000)
        self.catalog=Catalog(self.root/'share');self.meta=self.catalog.import_file(self.source)
        self.service=FileService(self.catalog,port=0,token='test-password')
        self.host,self.port=self.service.address
    def tearDown(self):self.service.close();self.tmp.cleanup()
    def test_list_download_and_upload(self):
        files=rpc(self.host,self.port,'test-password',{'op':'list'})['files']
        self.assertEqual(files[0]['name'],self.source.name)
        result=pull(self.host,self.port,'test-password',self.meta['id'],self.root/'received')
        self.assertTrue(result['verified'])
        self.assertEqual(digest(self.root/'received'/result['saved_as']),digest(self.source))
        result=push(self.host,self.port,'test-password',self.meta,self.source)
        self.assertTrue(result['verified']);self.assertEqual(len(self.catalog.list()),2)
    def test_background_job_and_history(self):
        import time
        manager=Manager(self.root/'workspace')
        try:
            job_id=manager.launch('pull',{'host':self.host,'port':self.port,'token':'test-password','file_id':self.meta['id']})['job_id']
            deadline=time.monotonic()+8
            while manager.jobs[job_id]['state'] in ('queued','running') and time.monotonic()<deadline:time.sleep(.02)
            job=manager.jobs[job_id]
            self.assertEqual(job['state'],'done',job)
            self.assertTrue(job['result']['verified'])
            self.assertNotIn('test-password',manager.history.read_text(encoding='utf-8'))
        finally:manager.close()

    def test_bad_token(self):
        self.assertRaises(ValueError,rpc,self.host,self.port,'wrong-password',{'op':'list'})
    def test_cancel_and_resume(self):
        state={'done':0}
        def progress(done,total,offset):state['done']=done
        with self.assertRaises(InterruptedError):
            pull(self.host,self.port,'test-password',self.meta['id'],self.root/'resume',progress,lambda:state['done']>=65536)
        result=pull(self.host,self.port,'test-password',self.meta['id'],self.root/'resume')
        self.assertGreater(result['resumed_bytes'],0)
        self.assertEqual(digest(self.root/'resume'/result['saved_as']),digest(self.source))
    def test_reject_invalid_id_and_corrupt_partial(self):
        self.assertRaises(ValueError,self.catalog.get,'../secret')
        dest=self.root/'bad';dest.mkdir()
        key=hashlib.sha256(f'{self.host}:{self.port}:{self.meta["id"]}:{self.meta["sha256"]}'.encode()).hexdigest()
        (dest/(key+'.part')).write_bytes(b'bad prefix')
        with self.assertRaises(ValueError):pull(self.host,self.port,'test-password',self.meta['id'],dest)
        self.assertFalse(list(dest.glob('*.part')))
    def test_empty_file(self):
        source=self.root/'empty.txt';source.write_bytes(b'');m=self.catalog.import_file(source)
        r=pull(self.host,self.port,'test-password',m['id'],self.root/'empty')
        self.assertEqual((self.root/'empty'/r['saved_as']).stat().st_size,0)

class WebTests(unittest.TestCase):
    def test_local_api_and_origin_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager=Manager(tmp);server=ThreadingHTTPServer(('127.0.0.1',0),handler_for(manager))
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            base='http://127.0.0.1:'+str(server.server_port)
            try:
                self.assertEqual(urllib.request.urlopen(base).status,200)
                request=urllib.request.Request(base+'/api/import/test.txt',data=b'actual file data',method='POST')
                r=json.load(urllib.request.urlopen(request));self.assertEqual(r['file']['size'],16)
                request=urllib.request.Request(base+'/api/jobs',data=b'{"kind":"experiment","clients":99}',headers={'Content-Type':'application/json'})
                with self.assertRaises(urllib.error.HTTPError) as ctx:urllib.request.urlopen(request)
                self.assertEqual(ctx.exception.code,400);ctx.exception.close()
                request=urllib.request.Request(base+'/api/status',headers={'Origin':'https://untrusted.test'})
                with self.assertRaises(urllib.error.HTTPError) as ctx:urllib.request.urlopen(request)
                self.assertEqual(ctx.exception.code,403);ctx.exception.close()
            finally:server.shutdown();server.server_close();thread.join();manager.close()

if __name__=='__main__':unittest.main()
