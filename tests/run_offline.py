"""Run all repository offline suites in separate, socket-blocked processes."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SUITES = [
    'test_version.py', 'test_onboarding.py',
    'test_crypto.py', 'test_p1p7.py', 'test_merge.py', 'test_speed.py',
    'test_audit2fix.py', 'test_audit12.py', 'test_receiver_hardening.py',
    'test_media_login_hardening.py', 'test_media_http_diagnostics.py', 'test_delivery_hardening.py',
    'test_media_integrity.py', 'test_media_read_progress.py',
    'test_worker_state.py', 'test_burst_ownership.py', 'test_latency_trace.py',
    'test_backend_registry.py', 'test_backend_dispatcher.py',
    'test_qa368_core_state.py', 'test_cli_worker_qa368.py', 'test_qa368_media.py',
    'test_sender_admission_fence.py',
    'test_deadletter_scan_r2.py',
    'test_pepe_registry.py', 'test_pepe_core_dispatcher.py',
    'test_pepe_input_provenance.py', 'test_remote_tasks.py',
    'test_remote_inspect.py',
    'test_output_inspect.py', 'test_output_review.py',
    'test_pepe_backend.py',
    'test_media_validation.py', 'test_failure_capture.py',
    'test_media_retention.py', 'test_inbox_media_diagnostics.py',
    'test_runtime_logs.py', 'test_supervision_events.py',
    'test_attachments.py', 'test_attachment_delivery.py',
    'test_attachment_originals.py', 'test_attachment_runtime.py', 'test_attachment_gc.py',
    'test_attachment_labels.py', 'test_codex_backend.py', 'test_claude_code_backend.py',
    'test_attachment_controls.py',
    'test_attachment_caution.py', 'test_attachment_r1_regressions.py',
    'test_media_public_cautions_r2.py',
    'test_attachment_terminal_reconcile.py',
    'test_attachment_stage_safety.py',
    'test_attachment_legacy_originals.py',
    'test_attachment_admission_isolation.py',
    'test_second_review_managed_paths.py',
    'test_second_review_admission.py',
    'test_second_review_labels.py',
    'test_image_first_transport.py', 'test_image_first_chain.py', 'test_image_first_send.py',
    'test_attachment_references_v2.py', 'test_round1_reference_runtime.py',
    'test_round1_rollback_guard.py',
    'test_cdn_transport.py', 'test_cdn_process.py', 'test_cdn_upload_integration.py',
    'test_cdn_trial.py', 'test_cdn_trial_budget.py',
    'test_recent_context_sequences.py', 'test_recent_context.py',
    'test_context_reason_diagnostics.py',
    'test_cloud_context.py', 'test_context_runtime.py',
]
GUARD = '''import os, runpy, socket, sys, tempfile
from pathlib import Path
root=Path(sys.argv[1]); target=Path(sys.argv[2]); state=sys.argv[3]
sys.path.insert(0,str(root))
def deny(*a,**kw): raise RuntimeError('offline suite forbids real sockets')
socket.socket.connect=deny; socket.socket.connect_ex=deny
socket.socket.bind=deny; socket.socket.listen=deny
socket.create_connection=deny; socket.getaddrinfo=deny
tempfile.tempdir=state
os.environ['WECHAT_BRIDGE_DIR']=state
import wechat_bridge.cli as cli
import wechat_bridge.store as store
import wechat_bridge.serve as serve
serve._bot_lock_root=lambda: str(Path(state)/'fake-bot-locks')
notice=str(Path(state)/'fake-relogin-notified')
cli.RELOGIN_NOTIFIED_PATH=notice; store.RELOGIN_NOTIFIED_PATH=notice
sys.argv=[str(target)]
runpy.run_path(str(target),run_name='__main__')
'''

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir',type=Path)
    args=parser.parse_args()
    output=args.output_dir or Path(tempfile.mkdtemp(prefix='wechat-offline-results-'))
    output.mkdir(parents=True,exist_ok=True)
    results=[]
    for suite in SUITES:
        with tempfile.TemporaryDirectory(prefix='wechat-offline-state-') as state:
            try:
                proc=subprocess.run([sys.executable,'-I','-c',GUARD,str(ROOT),
                    str(ROOT/'tests'/suite),state],cwd=ROOT,text=True,
                    stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=120)
                text,code=proc.stdout,proc.returncode
            except subprocess.TimeoutExpired as error:
                text=error.stdout or b''
                if isinstance(text,bytes):text=text.decode('utf-8','replace')
                code='TIMEOUT'
        (output/(suite+'.log')).write_text(text)
        result={'suite':suite,'exit':code,'status':'PASS' if code==0 else 'FAIL'}
        results.append(result)
        print(json.dumps(result,ensure_ascii=False),flush=True)
        if code!=0:print('\n'.join(text.splitlines()[-24:]),flush=True)
    record={'network':'real sockets blocked','scope':'offline only; not Muse/WeChat acceptance',
            'sourceRoot':str(ROOT),'results':results}
    (output/'results.json').write_text(json.dumps(record,ensure_ascii=False,indent=2)+'\n')
    print('Logs: '+str(output))
    return 0 if all(r['exit']==0 for r in results) else 1

if __name__=='__main__':raise SystemExit(main())
