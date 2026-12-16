"""Enroll a private installation and upgrade while its independent worker holds an fd."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import plistlib
import pwd
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import test_node_games as fixture

NODE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(NODE.parents[1]))
import deploy

PROGRAM=r'''
import fcntl,json,os,pathlib,socket,sys
args=sys.argv[1:]
if args[:1]==['runtime-info']:
    print(json.dumps({'schema':'phonefarm/runtime-identity@1','program':PROGRAM,'package_version':'fixture',
        'build':{'source_revision':REVISION,'source_dirty':False,'target':'fixture','profile':'test'},'supported_protocols':[]}));sys.exit()
if args[:1]==['lease']:
    print(json.dumps({'schema_version':1,'status':'clear','entries':[]}));sys.exit()
if args[:1]==['fixture-hold']:
    fd=os.open(args[2],os.O_RDWR|os.O_CREAT,0o600);fcntl.flock(fd,fcntl.LOCK_EX)
    sock=socket.create_connection(('127.0.0.1',int(args[1])))
    sock.sendall(b'ready');sock.recv(1);os.close(fd);sock.sendall(b'released');sys.exit()
print('{}');sys.exit(2)
'''


class BootServicePlanTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name)/'new node with spaces'
        self.home=Path(temporary.name)/'home'
        self.user=pwd.getpwuid(os.getuid()).pw_name
        self.env={'DEVLOCK_DIR':str(self.root/'locks'),'HG_CONFIG_DIR':str(self.root/'config'),'PATH':'/usr/bin:/bin'}

    def test_reports_uses_the_target_user_agent(self):
        token = self.root.parent / 'report.token'
        token.write_text('fixture-token')
        config = {'nodes': [{'url': 'http://fixture.invalid', 'token_file': str(token)}]}
        with patch.object(deploy.urllib.request, 'urlopen', return_value=io.BytesIO(b'{}')) as opened:
            deploy.reports(config, 0)
        request = opened.call_args.args[0]
        self.assertEqual(request.get_header('User-agent'), 'phonefarm-target/1')

    def test_reports_reaches_a_local_node_without_the_http_proxy(self):
        # http_proxy set (to reach GitHub) and no no_proxy: the node on 127.0.0.1 must still be read directly.
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        class Node(BaseHTTPRequestHandler):
            def do_GET(self):
                body=json.dumps({'service':{'revision':'r1'},'execution':{'programs':{}}}).encode()
                self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
            def log_message(self,*_):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Node);self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        token=self.root.parent/'local.token';token.write_text('fixture-token')
        config={'nodes':[{'url':'http://127.0.0.1:%d'%server.server_port,'token_file':str(token)}]}
        dead={'http_proxy':'http://127.0.0.1:9','HTTP_PROXY':'http://127.0.0.1:9'}
        with patch.dict(os.environ,dead):
            os.environ.pop('no_proxy',None);os.environ.pop('NO_PROXY',None)
            found=deploy.reports(config,0)
        self.assertNotIn('error',found[0],found)

    def test_macos_boot_plan_installs_a_user_owned_process_in_the_system_domain(self):
        node_id='a'*32
        label='com.hgamey.node.'+node_id
        installed='/Library/LaunchDaemons/'+label+'.plist'
        plan=deploy.service_plan(self.root,node_id,'darwin',self.home,self.env)
        plist=plistlib.loads(plan['content'])
        self.assertEqual(plist.get('UserName'),self.user)
        self.assertTrue(plist['KeepAlive'])
        self.assertEqual(plist['WorkingDirectory'],str(self.root))
        self.assertEqual(plist['EnvironmentVariables'],self.env)
        self.assertEqual(plan['stop'],[['sudo','-n','/bin/launchctl','bootout','system/'+label]])
        self.assertEqual(plan['start'],[['sudo','-n','/bin/launchctl','bootstrap','system',installed]])
        self.assertEqual(len(plan['prepare']),1,'join should need at most one sudo authentication')
        command=plan['prepare'][0]
        self.assertEqual(command[:3],['sudo','/bin/sh','-c'])
        self.assertEqual(command[5:7],[str(plan['path']),installed])
        self.assertEqual(command[7],self.user+' ALL=(root) NOPASSWD: /bin/launchctl bootout system/'+label+
                         ', /bin/launchctl bootstrap system '+installed)
        self.assertEqual(command[8],'/etc/sudoers.d/hgamey-node-'+node_id)
        self.assertIn('/usr/bin/install -o root -g wheel -m 644 "$1" "$2"',command[3])
        self.assertIn('/usr/sbin/visudo -cf "$rule"',command[3])
        self.assertLess(command[3].index('/usr/sbin/visudo'),command[3].index('/usr/bin/install'))
        self.assertIn('/usr/bin/install -o root -g wheel -m 440 "$rule" "$4"',command[3])
        self.assertNotIn('LaunchAgents',str(plan))

    def test_linux_boot_plan_skips_sudo_when_linger_is_already_enabled(self):
        linger=self.root.parent/'linger';linger.mkdir();(linger/self.user).write_text('')
        with patch.object(deploy,'LINGER_DIR',linger):
            plan=deploy.service_plan(self.root,'a'*32,'linux',self.home,self.env)
        self.assertEqual(plan['prepare'],[['systemctl','--user','daemon-reload']])

    def test_linux_boot_plan_enables_linger_before_reloading_the_user_service(self):
        with patch.object(deploy,'LINGER_DIR',self.root.parent/'no-linger'):
            plan=deploy.service_plan(self.root,'a'*32,'linux',self.home,self.env)
        self.assertEqual(plan['prepare'],[['sudo','loginctl','enable-linger',self.user],
                                         ['systemctl','--user','daemon-reload']])
        self.assertIn('KillMode=process',plan['content'].decode())
        self.assertIn('WantedBy=default.target',plan['content'].decode())

    def test_macos_rule_validation_failure_never_installs_system_files(self):
        plan=deploy.service_plan(self.root,'a'*32,'darwin',self.home,self.env)
        command=plan['prepare'][0]
        rejected=self.root.parent/'reject-rule'
        installed=self.root.parent/'record-install'
        marker=self.root.parent/'installed'
        rejected.write_text('#!/bin/sh\nexit 42\n');rejected.chmod(0o700)
        installed.write_text('#!/bin/sh\nprintf installed > "$BOOT_INSTALL_LOG"\n');installed.chmod(0o700)
        # Run the generated shell without sudo; both privileged tools are fixtures.
        script=command[3].replace('/usr/sbin/visudo',shlex.quote(str(rejected))).replace(
            '/usr/bin/install',shlex.quote(str(installed)))
        result=subprocess.run(['/bin/sh','-c',script,*command[4:]],
            env={**os.environ,'BOOT_INSTALL_LOG':str(marker)},capture_output=True,text=True)
        self.assertEqual(result.returncode,42,result.stdout+result.stderr)
        self.assertFalse(marker.exists())

    def test_macos_sudo_failure_stops_join_without_installing_a_login_agent(self):
        def enrolled(center,invite,name,data):
            (Path(data)/'_node').mkdir()
            return {'node_id':'a'*32}
        error=subprocess.CalledProcessError(1,['sudo','/bin/sh'])
        stderr=io.StringIO()
        with patch.object(deploy.sys,'platform','darwin'), patch('node_connector.join',side_effect=enrolled), \
                patch.object(deploy,'run',side_effect=error) as run, patch.object(deploy,'deploy') as publish, \
                contextlib.redirect_stderr(stderr):
            with self.assertRaises(subprocess.CalledProcessError):
                deploy.join_node('http://fixture.invalid','unused','worker',self.root,8765,'HEAD',False,home=self.home)
        self.assertEqual(run.call_count,1)
        publish.assert_not_called()
        self.assertIn('sudo',stderr.getvalue())
        self.assertIn('LaunchDaemon',stderr.getvalue())
        self.assertFalse((self.home/'Library/LaunchAgents').exists())


class NodeInstallTests(unittest.TestCase):
    program = PROGRAM

    def check_phone_lock(self, held):
        """The Cargo integration also probes a real PF device lock here."""

    def setUp(self):
        self.center=fixture.GameFlowTests();self.center.setUp()
        self.addCleanup(self.center.tearDown)
        self.temporary=tempfile.TemporaryDirectory();self.addCleanup(self.temporary.cleanup)
        self.base=Path(self.temporary.name)
        self.root=self.base/'installed node'
        self.home=self.base/'service files only'
        self.process=None
        platform = patch.object(deploy.sys, 'platform', 'linux')
        platform.start()
        self.addCleanup(platform.stop)
        self.addCleanup(self.stop)
        self.addCleanup(self.center.jobs.center.close)
        self.output=io.StringIO()
        self.launch_log=(self.base/'launcher.log').open('wb')
        self.addCleanup(self.launch_log.close)
        # CI checks out only HEAD. Make the second release in a private git store
        # instead of depending on repository history or fetching over the network.
        checkout = self.base / 'release-source'
        subprocess.run(['git', 'clone', '--quiet', '--shared', '--no-checkout', str(deploy.REPO), str(checkout)],
                       check=True, capture_output=True)
        repository = patch.object(deploy, 'REPO', checkout)
        repository.start()
        self.addCleanup(repository.stop)
        self.revision = deploy.git('rev-parse', 'HEAD')
        self.other = deploy.git('-c', 'user.name=Installation fixture', '-c', 'user.email=fixture@example.invalid',
                                'commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'Second private installation release')
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0));self.port=listener.getsockname()[1]
        extract=deploy.extract
        def extracted(sha,destination):
            extract(sha,destination)
            # Exercise this checkout's Python implementation before its commit exists.
            for source in NODE.glob('*.py'):
                shutil.copy2(source,destination/'harness-ops/node'/source.name)
        def built(sha,source,work,config):
            target=work/'builds'/sha;target.mkdir(parents=True,exist_ok=True)
            for _,_,name in deploy.PROGRAMS:
                program=target/name
                program.write_text('#!'+sys.executable+'\nPROGRAM='+repr(name)+'\nREVISION='+repr(sha)+'\n'+self.program)
                program.chmod(0o700)
            return target
        for name,value in [('extract',extracted),('build',built),('run',self.service_command)]:
            p=patch.object(deploy,name,side_effect=value);p.start();self.addCleanup(p.stop)

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate();self.process.wait(timeout=10)

    def service_command(self,argv,**kwargs):
        if argv[:1]==['sudo']:
            self.assertEqual(argv,['sudo','loginctl','enable-linger',pwd.getpwuid(os.getuid()).pw_name])
            return
        self.assertEqual(argv[0],'systemctl',argv)
        if 'stop' in argv:
            self.stop()
        elif argv[-1].endswith('.timer'):
            node_id=(self.root/'data/_node/id').read_text().strip()
            self.assertEqual(argv,['systemctl','--user','enable','--now',
                                  'hgamey-node-update-'+node_id+'.timer'])
        elif 'enable' in argv:
            self.process=subprocess.Popen([sys.executable,str(self.root/'harness-ops/node/node_launch.py'),
                '--config',str(self.root/'node-launch.json'),'--workdir',str(self.root),'--no-tunnel'],
                env={**os.environ,'DEVLOCK_DIR':str(self.root/'locks'),'HG_CONFIG_DIR':str(self.root/'config')},
                stdout=self.launch_log,stderr=subprocess.STDOUT)
        else:
            self.assertIn('daemon-reload',argv)

    def test_join_restart_and_upgrade_preserve_identity_and_a_live_lock_fd(self):
        invitation=self.center.jobs.directory.invite()
        with contextlib.redirect_stdout(self.output):
            result=deploy.join_node(self.center.url,invitation['code'],'installed',self.root,self.port,
                                    self.revision,False,home=self.home)
        self.assertEqual(result,0,self.output.getvalue())
        config=deploy.load_config(None,self.root/'deploy-node.json')
        connection=(self.root/'data/_node/center.json').read_bytes()
        node_id=(self.root/'data/_node/id').read_text().strip()
        self.assertEqual((self.root/'data/_node/center.json').stat().st_mode&0o777,0o600)
        self.assertEqual((self.root/'data/_node/admin.token').stat().st_mode&0o777,0o600)
        self.assertFalse((self.root/'data/_research').exists())
        listener=socket.socket();self.addCleanup(listener.close)
        listener.bind(('127.0.0.1',0));listener.listen();listener.settimeout(15)
        lock=self.root/'locks'/'held-by-worker';lock.parent.mkdir(exist_ok=True)
        spec={'bin':'phonefarm','argv':['fixture-hold',str(listener.getsockname()[1]),str(lock)],
              'device_access':'none','execution_node_id':node_id}
        done=threading.Event();update=self.center.jobs.center.targets.update
        def updated(jid,**fields):
            value=update(jid,**fields)
            if (fields.get('observation') or {}).get('queue',{}).get('state')=='done':done.set()
            return value
        with patch.object(self.center.jobs.center.targets,'update',side_effect=updated):
            code,job=self.center.call('POST','/jobs',headers={'X-Job':json.dumps(spec),'X-Request-ID':'hold-across-install'})
            self.assertEqual(code,200,job)
            child,_=listener.accept();self.addCleanup(child.close)
            self.assertEqual(child.recv(5),b'ready')
            self.check_phone_lock(True)
            with lock.open('rb') as probe:
                with self.assertRaises(BlockingIOError):fcntl.flock(probe,fcntl.LOCK_EX|fcntl.LOCK_NB)
                before=lock.stat().st_ino
                with contextlib.redirect_stdout(self.output):
                    self.assertEqual(deploy.deploy('installed',config,self.other,False,False),0)
                self.assertEqual(lock.stat().st_ino,before)
                with self.assertRaises(BlockingIOError):fcntl.flock(probe,fcntl.LOCK_EX|fcntl.LOCK_NB)
                self.check_phone_lock(True)
                self.assertEqual((self.root/'data/_node/center.json').read_bytes(),connection)
                self.assertEqual((self.root/'data/_node/id').read_text().strip(),node_id)
                child.sendall(b'x');self.assertEqual(child.recv(8),b'released')
                fcntl.flock(probe,fcntl.LOCK_EX|fcntl.LOCK_NB)
            # This is a separate installed process, using the real 30-second report interval.
            self.assertTrue(done.wait(45),'reconnected executor did not report completion')
        self.check_phone_lock(False)
        self.assertEqual(len(self.center.jobs.directory.list()),1)
        self.assertEqual(self.center.call('GET','/jobs/'+job['id'])[1]['queue']['state'],'done')
        self.assertEqual(deploy.reports(config,0)[0]['service'],self.other)
        self.assertNotIn(json.loads(connection)['token'],self.output.getvalue())
        self.assertIn('KillMode=process',
                      (self.home/'.config/systemd/user'/('hgamey-node-'+node_id+'.service')).read_text())

    def test_linux_service_is_accepted_by_systemd(self):
        env={'DEVLOCK_DIR':str(self.root/'locks'),'HG_CONFIG_DIR':str(self.root/'config'),'PATH':'/usr/bin:/bin'}
        plan=deploy.service_plan(self.root,'a'*32,'linux',self.home,env)
        plan['path'].parent.mkdir(parents=True)
        plan['path'].write_bytes(plan['content'])
        analyzer=shutil.which('systemd-analyze')
        if analyzer:
            runtime=self.base/'runtime'
            runtime.mkdir(mode=0o700)
            result=subprocess.run([analyzer,'--user','verify',str(plan['path'])],
                env={**os.environ,'XDG_RUNTIME_DIR':str(runtime)},capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        working_directory=next(line for line in plan['content'].decode().splitlines()
                               if line.startswith('WorkingDirectory='))
        self.assertEqual(working_directory,'WorkingDirectory='+str(self.root))

    def test_join_refuses_existing_or_nonempty_roots_before_spending_an_invitation(self):
        for existing in (False, True):
            with self.subTest(existing_installation=existing):
                root=self.base/('existing installation' if existing else 'unrelated files')
                root.mkdir()
                files={'keep.txt': b'keep this file'}
                if existing:
                    files.update({'data/_node/id': b'cccccccccccccccccccccccccccccccc\n',
                        'node-launch.json': b'{"old-center":true,"DEVLOCK_DIR":"/old/locks"}',
                        'deploy-node.json': b'{"root":"/old/center","HG_CONFIG_DIR":"/old/config"}',
                        'locks/owner': b'original lock inode'})
                for name, contents in files.items():
                    path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(contents)
                before={str(p.relative_to(root)): (p.read_bytes(),p.stat().st_ino,p.stat().st_mtime_ns)
                        for p in root.rglob('*') if p.is_file()}
                invitation=self.center.jobs.directory.invite()
                with patch.object(deploy,'deploy') as publish:
                    with self.assertRaises(deploy.DeployError):
                        deploy.join_node(self.center.url,invitation['code'],'overwrite-'+str(existing).lower(),root,self.port,
                                         self.revision,False,home=self.home)
                    publish.assert_not_called()
                after={str(p.relative_to(root)): (p.read_bytes(),p.stat().st_ino,p.stat().st_mtime_ns)
                       for p in root.rglob('*') if p.is_file()}
                self.assertEqual(after,before)
                self.assertEqual(self.center.jobs.directory.list(),[])
                self.assertIn(invitation['id'],[value['id'] for value in self.center.jobs.directory.invites()])
                self.assertFalse((self.home/'.config/systemd/user').exists())

    def test_join_cli_requires_an_explicit_root_before_enrollment(self):
        with patch.object(deploy,'join_node') as join, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                deploy.main(['join','--center',self.center.url,'--invite','unused','--name','worker'])
        self.assertEqual(error.exception.code,2)
        join.assert_not_called()

    def test_macos_service_has_one_outbound_executor_and_the_same_fixed_paths(self):
        env={'DEVLOCK_DIR':str(self.root/'locks'),'HG_CONFIG_DIR':str(self.root/'config'),'PATH':'/usr/bin:/bin'}
        plan=deploy.service_plan(self.root,'a'*32,'darwin',self.home,env)
        value=plistlib.loads(plan['content'])
        self.assertEqual(value['EnvironmentVariables'],env)
        self.assertEqual(value['WorkingDirectory'],str(self.root))
        self.assertIn('--no-tunnel',value['ProgramArguments'])
        self.assertIn(str(self.root/'node-launch.json'),value['ProgramArguments'])
        self.assertNotIn('token',str(value).lower())
        label='com.hgamey.node.'+'a'*32
        self.assertEqual(plan['start'],[['sudo','-n','/bin/launchctl','bootstrap','system',
                                        '/Library/LaunchDaemons/'+label+'.plist']])
        self.assertEqual(plan['stop'],[['sudo','-n','/bin/launchctl','bootout','system/'+label]])


if __name__=='__main__':unittest.main()
