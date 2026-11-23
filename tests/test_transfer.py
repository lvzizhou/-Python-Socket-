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
            local=manager.catalog.import_file(self.source)
            job_id=manager.launch('pull',{'file_id':local['id']})['job_id']
            deadline=time.monotonic()+8
            while manager.jobs[job_id]['state'] in ('queued','running') and time.monotonic()<deadline:time.sleep(.02)
            job=manager.jobs[job_id]
            self.assertEqual(job['state'],'done',job)
            self.assertTrue(job['result']['verified'])
            self.assertNotIn('test-password',manager.history.read_text(encoding='utf-8'))
        finally:manager.close()

    def test_local_manager_auto_service_interrupt_resume_and_duplicate(self):
        import time
        manager=Manager(self.root/'single-pc')
        def wait(ident):
            end=time.monotonic()+8
            while manager.jobs[ident]['state'] in ('queued','running') and time.monotonic()<end:time.sleep(.01)
            return manager.jobs[ident]
        try:
            self.assertTrue(manager.snapshot()['service']['running'])
            local=manager.catalog.import_file(self.source)
            first=manager.launch('pull',{'file_id':local['id'],'profile':'interrupt','rate_mib':1})['job_id']
            with self.assertRaises(ValueError):manager.launch('pull',{'file_id':local['id']})
            self.assertEqual(wait(first)['state'],'error')
            second=manager.launch('pull',{'file_id':local['id']})['job_id']
            result=wait(second)
            self.assertEqual(result['state'],'done',result)
            self.assertGreater(result['result']['resumed_bytes'],0)
            self.assertEqual(digest(manager.downloads/result['result']['saved_as']),digest(self.source))
            self.assertEqual(len(manager.snapshot()['received']),1)
        finally:manager.close()

    def test_resume_after_manager_restart_and_shutdown_cleanup(self):
        import time
        workspace=self.root/'restart'
        manager=Manager(workspace)
        local=manager.catalog.import_file(self.source)
        ident=manager.launch('pull',{'file_id':local['id'],'rate_mib':1})['job_id']
        deadline=time.monotonic()+5
        while manager.jobs[ident]['done']<65536 and time.monotonic()<deadline:time.sleep(.01)
        manager.close()
        self.assertFalse(any(t.is_alive() for t in manager.threads))
        self.assertEqual(manager.jobs[ident]['state'],'cancelled')
        manager=Manager(workspace)
        try:
            ident=manager.launch('pull',{'file_id':local['id']})['job_id']
            deadline=time.monotonic()+5
            while manager.jobs[ident]['state'] in ('queued','running') and time.monotonic()<deadline:time.sleep(.01)
            self.assertEqual(manager.jobs[ident]['state'],'done',manager.jobs[ident])
            self.assertGreater(manager.jobs[ident]['result']['resumed_bytes'],0)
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
