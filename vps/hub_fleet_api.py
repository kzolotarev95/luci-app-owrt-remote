"""Bounded HTTP adapter for the durable migration coordinator.

Agent replies contain fixed decisions only. Passwords, profiles and new keys
are never returned by these endpoints. Starting a fleet cutover still requires
the separately verified deployment driver, not an HTTP caller's shell text.
"""
from collections import OrderedDict, deque
import ipaddress
import json
import re
import secrets
import threading
import time
import urllib.parse
import uuid

AGENT_PATH='/api/agent/migration'
OWNER_PATH='/api/security-migration'
RECEIPT_KEYS={'schema','router_id','id','phase','profile_sha256','intentional_stop'}
PHASES={'prepared','armed','trial','committed','rolled_back','failed'}


class RequestError(Exception):
    def __init__(self,status,message):
        self.status,self.message=status,message
        super().__init__(message)


class PollBudget:
    """Only authenticated node identities enter this bounded cache."""
    def __init__(self,clock=time.monotonic,burst=8,window=4,capacity=4096):
        self.clock,self.burst,self.window,self.capacity=clock,burst,window,capacity
        self.lock=threading.Lock()
        self.nodes=OrderedDict()

    def admit(self,ident):
        now=self.clock()
        with self.lock:
            values=self.nodes.pop(ident,deque())
            while values and values[0]<=now-self.window: values.popleft()
            self.nodes[ident]=values
            while len(self.nodes)>self.capacity: self.nodes.popitem(last=False)
            if len(values)>=self.burst:
                raise RequestError(429,'Слишком частый опрос агента; повторите через секунду.')
            values.append(now)


def profile(row,node,derive_token,public_url):
    """Canonical private bytes for pinned SSH transfer; never an API reply."""
    url=urllib.parse.urlsplit(public_url)
    if (url.scheme!='https' or not url.hostname or url.username or url.password or
            url.path not in ('','/') or url.query or url.fragment):
        raise ValueError('Для перехода нужен настроенный HTTPS origin Hub.')
    host=url.hostname.encode('idna').decode('ascii')
    # Match the device protocol's origin grammar; IPv6 origins need an
    # explicitly tested protocol extension, not an implicit string rewrite.
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9.-]*',host):
        raise ValueError('Для перехода укажите DNS-имя HTTPS Hub.')
    origin='https://'+host+(':'+str(url.port) if url.port and url.port!=443 else '')
    for key in ('uuid','ssh_uuid'):
        if str(uuid.UUID(node[key]))!=node[key]: raise ValueError('Неверная идентичность профиля.')
    address=str(row.get('vps_host') or host)
    if not re.fullmatch(r'(?:[A-Za-z0-9][A-Za-z0-9.:-]{0,252}|\[[a-fA-F0-9:]+\])',address):
        raise ValueError('Неверный адрес VPS в карточке.')
    port=row.get('vless_port',8443)
    if type(port) is not int or not 1<=port<=65535: raise ValueError('Неверный порт VPS.')
    future=dict(row,vless_uuid=node['uuid'])
    data={'schema':1,'operation':node['op'],'router_id':row['id'],'hub_url':origin,
          'hub_token':derive_token(future),'vps_host':address,'vps_port':port,
          'vless_uuid':node['uuid'],'ssh_vless_uuid':node['ssh_uuid'],'tls_server_name':host}
    return (json.dumps(data,sort_keys=True,separators=(',',':'))+'\n').encode()


def read_json(handler,limit):
    length=handler.headers.get('Content-Length','')
    content_type=handler.headers.get('Content-Type','').split(';',1)[0].strip().lower()
    if handler.headers.get('Transfer-Encoding') or not length.isdecimal() or content_type!='application/json':
        raise RequestError(400,'Ожидается небольшой запрос JSON с Content-Length.')
    if len(length)>7 or not 0<int(length)<=limit: raise RequestError(413,'Превышен размер запроса.')
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result: raise ValueError('duplicate key')
            result[key]=value
        return result
    timeout=handler.connection.gettimeout()
    try:
        handler.connection.settimeout(5)
        raw=handler.rfile.read(int(length))
        handler._fleet_body_consumed=True
        if len(raw)!=int(length): raise ValueError('incomplete body')
        data=json.loads(raw.decode('utf-8'),object_pairs_hook=unique)
        if not isinstance(data,dict): raise ValueError('object required')
        return data
    except (OSError,ValueError,UnicodeError,RecursionError):
        raise RequestError(400,'Некорректный JSON.') from None
    finally: handler.connection.settimeout(timeout)


def receipt(data):
    if (set(data)!=RECEIPT_KEYS or type(data.get('schema')) is not int or data['schema']!=1 or
            not isinstance(data.get('router_id'),str) or
            not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}',data['router_id']) or
            not isinstance(data.get('id'),str) or not re.fullmatch('[a-f0-9]{32}',data['id']) or
            not isinstance(data.get('profile_sha256'),str) or not re.fullmatch('[a-f0-9]{64}',data['profile_sha256']) or
            not isinstance(data.get('phase'),str) or data['phase'] not in PHASES or
            not isinstance(data.get('intentional_stop'),bool)):
        raise RequestError(400,'Неверный формат подтверждения агента.')
    return data


def https(handler):
    if getattr(handler.server,'is_tls',False): return True
    # Forwarded headers are trusted only from the local TLS terminator. A
    # remote connection cannot enable this API by asserting X-Forwarded-Proto.
    try: local=ipaddress.ip_address(handler.client_address[0]).is_loopback
    except (ValueError,IndexError): return False
    return local and handler.headers.get('X-Forwarded-Proto','').strip().lower()=='https'


def origin(handler):
    sent=handler.headers.get('Origin')
    if sent and sent!=handler.request_origin():
        raise RequestError(403,'Недопустимый источник запроса.')


def reply_error(handler,error):
    # Early HTTPS/Origin rejection can precede body consumption. Closing a TCP
    # socket with a small queued body may reset it before the client sees 403.
    # Drain only bounded, declared JSON; never wait indefinitely on a sender.
    length=handler.headers.get('Content-Length','')
    if (not getattr(handler,'_fleet_body_consumed',False) and not handler.headers.get('Transfer-Encoding')
            and length.isdecimal() and len(length)<=5 and 0<int(length)<=8192):
        timeout=handler.connection.gettimeout()
        try:
            handler.connection.settimeout(.2)
            handler.rfile.read(int(length))
        except (OSError,ValueError): pass
        finally: handler.connection.settimeout(timeout)
    handler.send_json(error.status,{'ok':False,'error':error.message},
                      [('Retry-After','1')] if error.status==429 else None)


def dispatch_get(handler,path):
    if path!=OWNER_PATH: return False
    if handler.require_owner(json_mode=True):
        try:
            state=handler.app.fleet.snapshot()
            controls=bool(getattr(handler.app,'fleet_controls_enabled',lambda:False)())
            active=state['phase'] not in {'idle','failed','complete'}
            handler.send_json(200,{'ok':True,**state,'csrf':handler.app.fleet_csrf,
                                  'transport_secure':https(handler),'can_start':controls and active,
                                  'access_ready':controls and state['phase'] in {'preparing','waiting_access','waiting_devices'},
                                  'selection_ready':controls and state['phase'] in {'preparing','waiting_access','waiting_devices'},
                                  'can_recover':controls and state['phase']=='failed' and not state.get('commit_decided') and
                                      any(n['phase']=='rolled_back' for n in state['nodes']) and
                                      all(n['phase'] in {'rolled_back','skipped_empty','not_installed','removed'} for n in state['nodes']),
                                  'notice':'' if controls else 'Автоматический переход пока закрыт или ожидает подтверждения установки Hub.'})
        except Exception:
            handler.send_json(503,{'ok':False,'error':'Не удалось прочитать состояние перехода. Повторите проверку.'})
    return True


def panel_html():
    """Owner-only controls; all received strings are rendered as text."""
    return r'''<style id="hub-fleet-style">
#fleetNotice[hidden],#fleetDialog[hidden],#fleetEditor[hidden]{display:none!important}
#fleetNotice{display:flex;align-items:center;justify-content:center;gap:12px;flex-wrap:wrap;margin:0 0 14px;padding:12px;border:1px solid #b49252;border-radius:12px;background:#24221d;color:#e8cd91;text-align:center}
#fleetNotice button,#fleetDialog button{min-width:0;min-height:34px;margin:0;padding:8px 13px;border:1px solid #393a40;border-radius:8px;background:#25262c;color:#eee;font:inherit;cursor:pointer;box-shadow:none}
#fleetDialog button:disabled{opacity:.45;cursor:default}
#fleetDialog{position:fixed;inset:0;z-index:2600;display:grid;place-items:center;padding:20px;background:#000a;backdrop-filter:blur(5px)}
body.hubFleetOpen{overflow:hidden}
#fleetDialog .fleetCard{width:min(820px,100%);max-height:calc(100svh - 40px);overflow:auto;overscroll-behavior:contain;padding:22px;border:1px solid #34353c;border-radius:18px;background:#17181d;color:#e8e8ed;box-shadow:0 24px 90px #0009;font:13px/1.55 system-ui,sans-serif}
#fleetDialog .fleetHead{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px}
#fleetDialog h2{margin:0;font-size:18px;color:#f4f4f6;text-align:left}
#fleetDialog #fleetClose{flex:none;min-height:30px;padding:5px 10px;font-size:12px}
#fleetDialog p{margin:8px 0;color:#abacb9}
#fleetDialog .fleetSummary{text-align:center;padding:16px;border:1px solid #33343b;border-radius:12px;background:#1e1f25}
#fleetDialog #fleetPhase{display:block;font-size:16px;color:#eee}
#fleetDialog progress{display:block;width:100%;height:7px;margin:12px 0;accent-color:#59cbaa}
#fleetDialog #fleetCounts{color:#d7d8df}
#fleetDialog #fleetError:empty{display:none}
#fleetDialog #fleetError{padding:10px;border:1px solid #954d4d;border-radius:8px;color:#ff8686;white-space:pre-wrap;overflow-wrap:anywhere;text-align:center}
#fleetDialog .fleetNode{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 2px;border-bottom:1px solid #303138}
#fleetDialog .fleetNode strong{display:block;color:#ededf2;overflow-wrap:anywhere}
#fleetDialog .fleetNode small{color:#9d9eab}
#fleetDialog .fleetNodeDetails{min-width:0;flex:1}
#fleetDialog .fleetPick{width:18px;height:18px;flex:0 0 18px;accent-color:#59cbaa}
#fleetDialog #fleetSelection[hidden]{display:none!important}
#fleetDialog #fleetRecover[hidden]{display:none!important}
#fleetDialog #fleetSelection{padding:12px;margin-bottom:8px;border:1px solid #34353c;border-radius:10px}
#fleetDialog .fleetEmptyTrust{display:flex;align-items:center;gap:8px;margin:10px 0}
#fleetDialog .fleetEmptyTrust input{width:18px;height:18px;flex:0 0 18px;accent-color:#59cbaa}
#fleetDialog .fleetNodeState{display:block;color:#dfc68b}
#fleetDialog .fleetNodeError{display:block;color:#ff8686;white-space:pre-wrap;overflow-wrap:anywhere}
#fleetDialog .fleetNodeDone{color:#65cfaa}
#fleetDialog #fleetEditor{margin-top:14px;padding:16px;border:1px solid #4c514c;border-radius:12px;background:#202127}
#fleetDialog #fleetEditor h3{margin:0 0 12px;text-align:center;font-size:15px;color:#eee}
#fleetDialog label{display:block;margin:10px 0;color:#ddd}
#fleetDialog input[type=password],#fleetDialog textarea{display:block;width:100%;min-width:0;margin-top:5px;padding:10px;border:1px solid #44454e;border-radius:8px;background:#18191f;color:#efeff4;font:13px/1.45 system-ui,sans-serif;box-shadow:none}
#fleetDialog textarea{resize:vertical;min-height:72px;overflow-wrap:anywhere;word-break:break-all}
#fleetDialog .fleetTrust{display:flex;align-items:flex-start;gap:8px}
#fleetDialog .fleetTrust input{flex:none;width:16px;height:16px;margin:3px 0 0;accent-color:#59cbaa}
#fleetDialog #fleetFingerprint{display:block;margin:8px 0;font:12px/1.6 ui-monospace,monospace;overflow-wrap:anywhere;color:#e6cc91}
#fleetDialog .fleetActions{display:flex;justify-content:center;gap:8px;flex-wrap:wrap;margin-top:14px}
#fleetDialog #fleetSave{border-color:#437964;background:#243d33;color:#8be0bc}
#fleetDialog .fleetFoot{margin-top:15px;padding-top:10px;border-top:1px solid #33343b;text-align:center}
#fleetDialog :focus-visible{outline:2px solid #81bdb0;outline-offset:3px}
@media(max-width:600px){#fleetDialog{padding:10px}#fleetDialog .fleetCard{padding:15px;max-height:calc(100svh - 20px)}#fleetDialog .fleetNode{flex-wrap:wrap}#fleetDialog h2{font-size:16px}#fleetDialog .fleetNode button{margin-left:auto}}
</style>
<div id="fleetNotice" hidden><span id="fleetNoticeText"></span><button type="button" data-fleet-open>Открыть ход перехода</button></div>
<div id="fleetDialog" hidden>
 <section class="fleetCard" role="dialog" aria-modal="true" aria-labelledby="fleetTitle" tabindex="-1">
  <div class="fleetHead"><h2 id="fleetTitle">Защита удалённых роутеров</h2><button type="button" id="fleetClose">Закрыть</button></div>
  <p>Обновление агентов, индивидуальные ключи и переход Xray на TLS. Имена, группы, заметки и настройки сети сохраняются. Подготовка выполняется последовательно; переключение ожидает подтверждения выбранных агентов.</p>
  <div class="fleetSummary" role="status" aria-live="polite"><strong id="fleetPhase">Читается состояние…</strong><div id="fleetCounts"></div><progress id="fleetProgress" max="1" value="0" aria-label="Подтверждено роутеров"></progress><span id="fleetElapsed"></span></div>
  <p id="fleetNoticeDetail"></p><p id="fleetError" role="alert"></p>
  <div id="fleetSelection" hidden>
   <p>Выберите роутеры для перехода. Невыбранные карточки сохранятся и будут пропущены как пустые. Подготовленных агентов снять с выбора нельзя.</p>
   <div class="fleetActions"><button type="button" id="fleetSelectAll">Выбрать все</button><button type="button" id="fleetSelectPrepared">Только подготовленные</button></div>
   <label class="fleetEmptyTrust"><input type="checkbox" id="fleetEmptyConfirm"><span>Подтверждаю: невыбранные карточки пустые и не используются.</span></label>
   <button type="button" id="fleetSelectionSave" disabled>Сохранить выбор</button><span id="fleetSelectionCount"></span>
  </div>
  <div id="fleetNodes"></div>
  <form id="fleetEditor" hidden autocomplete="off">
   <h3 id="fleetEditorTitle">SSH-доступ к роутеру</h3>
   <p>Первое обновление старого агента требует работающего SSH-туннеля. При разных паролях укажите доступ отдельно для каждого роутера. Без доступа узел останется в ожидании; его настройки сохранятся.</p>
   <label>SSH-пароль пользователя root<input id="fleetPassword" type="password" maxlength="1024" autocomplete="off" placeholder="Пусто — использовать SSH-ключ VPS"></label>
   <button type="button" id="fleetObserve">Получить SSH-ключ через туннель</button>
   <label>Публичный SSH-ключ роутера<textarea id="fleetHostKey" rows="2" maxlength="4096" spellcheck="false" placeholder="ssh-ed25519 AAAA…"></textarea></label>
   <code id="fleetFingerprint">Отпечаток пока не получен</code>
   <label class="fleetTrust"><input id="fleetTrust" type="checkbox" disabled><span>Я сверил этот отпечаток с ключом своего роутера. Получение ключа через туннель само по себе не подтверждает его подлинность.</span></label>
   <p>Пароль временно хранится на VPS в зашифрованном виде, до 24 часов. Панель не сохраняет его в браузере. После завершения перехода временный доступ удаляется.</p>
   <div class="fleetActions"><button type="submit" id="fleetSave" disabled>Сохранить доступ</button><button type="button" id="fleetCancel">Отмена</button></div>
  </form>
  <div class="fleetActions"><button type="button" id="fleetRefresh">Обновить состояние</button><button type="button" id="fleetRecover" hidden>Вернуть к подготовке</button><button type="button" id="fleetResume" disabled>Продолжить фоновую проверку</button></div>
  <p class="fleetFoot">Закрытие окна не останавливает фоновую службу. При ошибке до подтверждённого переключения сохраняется прежний рабочий профиль; после подтверждения выполняется восстановление защищённого подключения.</p>
 </section>
</div>
<script id="hub-fleet-controller">
(() => {
  const root=document.getElementById('fleetDialog'); if(!root) return;
  // .wrap creates its own stacking context; keep the modal above the mobile
  // sidebar/backdrop rather than trying ever larger child z-index values.
  if(root.parentElement!==document.body)document.body.append(root);
  const previous=window.__hubFleetPanelV1;
  if(previous?.root===root){previous.refresh();return;}
  if(previous)previous.destroy();
  const el=id=>document.getElementById(id), life=new AbortController();
  const phases={idle:'Переход не запущен',preparing:'Подготовка роутеров',waiting_access:'Ожидается SSH-доступ',waiting_devices:'Ожидаются устройства',arming:'Подтверждение готовности агентов',activating:'Включается пробное TLS-подключение',trial:'Проверяются Heartbeat и туннели',committing:'Подтверждается новое подключение',retiring:'Завершение перехода',rolling_back:'Восстанавливается рабочий профиль',complete:'Переход завершён',failed:'Переход приостановлен'};
  const nodes={waiting_access:'Нужен SSH-доступ',queued:'В очереди',offline:'SSH-туннель недоступен',installing:'Установка подписанного агента',waiting_agent:'Ожидается ответ агента',prepared:'Агент подготовлен',armed:'Готов к пробному подключению',trial:'Пробное TLS-подключение',verified:'Подключение проверено',committed:'Подтверждено агентом',confirmed:'TLS и туннель подтверждены',configured_stopped:'TLS настроен; Xray остановлен владельцем',not_installed:'Агент ещё не устанавливался',removed:'Удалён',rolled_back:'Прежний профиль восстановлен',failed:'Ошибка подготовки'};
  nodes.skipped_empty='Пропущен — пустая карточка';
  phases.recovering='Проверка восстановленных профилей';
  const needsAccess=new Set(['waiting_access','offline','queued']), picks=new Map();
  let state=null, timer=null, pollRequest=null, actionRequest=null, stopped=false, busy=false, selected='', keyVersion=0, lastFocus=null, listSignature='', refreshWanted=false, actionError='';
  function listen(target,event,fn){ target.addEventListener(event,fn,{signal:life.signal}); }
  function clearEditor(){selected='';keyVersion++;el('fleetEditor').hidden=true;el('fleetPassword').value='';el('fleetHostKey').value='';el('fleetTrust').checked=false;el('fleetTrust').disabled=true;el('fleetSave').disabled=true;el('fleetFingerprint').textContent='Отпечаток пока не получен';}
  function close(){root.hidden=true;document.body.classList.remove('hubFleetOpen');clearEditor();if(lastFocus&&lastFocus.isConnected)lastFocus.focus({preventScroll:true});}
  function open(){lastFocus=document.activeElement;root.hidden=false;document.body.classList.add('hubFleetOpen');el('fleetClose').focus({preventScroll:true});refresh();}
  function fail(message){el('fleetError').textContent=message;}
  async function request(suffix,body,controller){
    const timeout=setTimeout(()=>controller.abort(),12000);
    try{
      const response=await fetch('/api/security-migration'+suffix,{method:body===undefined?'GET':'POST',credentials:'same-origin',cache:'no-store',redirect:'error',signal:controller.signal,headers:body===undefined?{}:{'Content-Type':'application/json','X-Migration-CSRF':state?.csrf||''},body:body===undefined?undefined:JSON.stringify(body)});
      const data=await response.json();
      if(!response.ok||!data.ok)throw new Error(data.error||'Не удалось получить ответ Hub.');
      return data;
    }finally{clearTimeout(timeout);}
  }
  function schedule(delay){clearTimeout(timer);timer=null;if(!stopped&&!document.hidden)timer=setTimeout(poll,delay);}
  function refresh(){if(pollRequest)refreshWanted=true;else schedule(0);}
  async function poll(){
    timer=null;if(stopped||document.hidden||pollRequest)return;
    const controller=new AbortController();pollRequest=controller;
    try{const data=await request('',undefined,controller);if(!stopped)render(data);}
    catch(error){if(!stopped&&error.name!=='AbortError'&&!root.hidden)fail(error.message||'Связь с Hub прервана. Повторите проверку.');}
    finally{if(pollRequest===controller)pollRequest=null;const delay=refreshWanted?0:root.hidden?15000:3000;refreshWanted=false;schedule(delay);}
  }
  function updateElapsed(){
    if(!state?.started_at){el('fleetElapsed').textContent='';return;}
    const seconds=Math.max(0,Math.floor((['complete','failed'].includes(state.phase)?state.updated_at:Date.now()/1000)-state.started_at));
    el('fleetElapsed').textContent='Время перехода: '+Math.floor(seconds/60)+' мин '+seconds%60+' сек';
  }
  function render(data){
    state=data;const active=!['idle','complete'].includes(data.phase);
    el('fleetNotice').hidden=!active;
    el('fleetNoticeText').textContent=data.phase==='failed'?'Переход защиты роутеров требует внимания.':'Переход защиты роутеров: подтверждено '+data.confirmed+' из '+data.total;
    el('fleetPhase').textContent=phases[data.phase]||'Неизвестный этап';
    el('fleetCounts').textContent=data.phase==='idle'?'':('Подготовлено '+(data.prepared||0)+' · Подтверждено '+data.confirmed+' из '+data.total+(data.skipped?' · Пропущено '+data.skipped:''));
    el('fleetProgress').max=Math.max(1,data.total||0);el('fleetProgress').value=data.phase==='complete'?Math.max(1,data.total||0):data.confirmed||0;
    el('fleetNoticeDetail').textContent=!data.transport_secure?'Для передачи SSH-доступа откройте Hub по HTTPS.':data.notice||'';
    el('fleetResume').disabled=busy||!data.can_start||!data.transport_secure;
    el('fleetRecover').hidden=!data.can_recover;
    el('fleetRecover').disabled=busy||!data.transport_secure;
    if(data.selection_required&&data.phase==='preparing')el('fleetNoticeDetail').textContent='Подготовка восстановлена. Проверьте роутеры и сохраните выбор для новой попытки. До этого TLS не переключается.';
    if(!busy)fail(actionError||data.error||'');
    el('fleetSelection').hidden=!data.selection_ready;
    const signature=JSON.stringify([(data.nodes||[]).map(node=>[node.id,node.name,node.phase,node.error,node.selected,node.selection_locked]),data.access_ready,data.selection_ready,data.transport_secure]);
    if(signature!==listSignature){
      listSignature=signature;const fragment=document.createDocumentFragment();
      for(const node of data.nodes||[]){
        const row=document.createElement('div');row.className='fleetNode';
        const pick=document.createElement('input');pick.type='checkbox';pick.className='fleetPick';pick.dataset.pick=node.id;pick.setAttribute('aria-label','Выбрать '+node.id);
        if(node.selection_locked)picks.delete(node.id);
        pick.checked=picks.has(node.id)?picks.get(node.id):node.selected!==false;
        pick.disabled=busy||!data.selection_ready||!data.transport_secure||node.selection_locked;
        row.append(pick);
        const detail=document.createElement('div');detail.className='fleetNodeDetails';
        const name=document.createElement('strong');name.textContent=node.name||node.id;
        const id=document.createElement('small');id.textContent=node.id;
        const phase=document.createElement('span');phase.className='fleetNodeState'+(['confirmed','configured_stopped'].includes(node.phase)?' fleetNodeDone':'');phase.textContent=nodes[node.phase]||'Неизвестный этап';
        detail.append(name,id,phase);
        if(node.error){const error=document.createElement('span');error.className='fleetNodeError';error.textContent=node.error;detail.append(error);}
        row.append(detail);
        if(needsAccess.has(node.phase)){const button=document.createElement('button');button.type='button';button.textContent='SSH-доступ';button.disabled=!data.access_ready||!data.transport_secure;button.dataset.node=node.id;row.append(button);}
        fragment.append(row);
      }
      el('fleetNodes').replaceChildren(fragment);
    }
    if(selected&&(!(data.nodes||[]).some(node=>node.id===selected&&needsAccess.has(node.phase))||!data.access_ready))clearEditor();
    selectionControls();updateElapsed();
    if(active&&data.id){try{if(sessionStorage.getItem('hub-fleet-seen')!==data.id){sessionStorage.setItem('hub-fleet-seen',data.id);if(root.hidden)open();}}catch(_){}}
  }
  async function fingerprint(){
    const version=++keyVersion;el('fleetTrust').checked=false;el('fleetTrust').disabled=true;el('fleetSave').disabled=true;el('fleetFingerprint').textContent='Проверяется формат ключа…';
    try{
      const parts=el('fleetHostKey').value.trim().split(/\s+/);
      if(parts.length!==2||!/^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521))$/.test(parts[0]))throw new Error();
      const raw=Uint8Array.from(atob(parts[1]),char=>char.charCodeAt(0));
      if(raw.length<32||raw.length>4096)throw new Error();
      const hash=new Uint8Array(await crypto.subtle.digest('SHA-256',raw));
      if(version!==keyVersion)return;
      el('fleetFingerprint').textContent='SHA256:'+btoa(String.fromCharCode(...hash)).replace(/=+$/,'');el('fleetTrust').disabled=false;
    }catch(_){if(version===keyVersion)el('fleetFingerprint').textContent='Введите публичный SSH-ключ или получите его через туннель.';}
  }
  async function action(suffix,body,onSuccess){
    if(busy||stopped)return;busy=true;actionError='';const controller=new AbortController();actionRequest=controller;
    el('fleetSave').disabled=true;el('fleetObserve').disabled=true;el('fleetResume').disabled=true;fail('');
    try{const data=await request(suffix,body,controller);if(!stopped)await onSuccess(data);}
    catch(error){if(!stopped){actionError=error.name==='AbortError'?'Не удалось дождаться ответа. Проверьте состояние перед повторной отправкой.':error.message||'Операция не завершена.';fail(actionError);}}
    finally{busy=false;actionRequest=null;if(suffix==='/access')el('fleetPassword').value='';el('fleetObserve').disabled=false;el('fleetSave').disabled=!selected||!el('fleetTrust').checked;if(state)el('fleetResume').disabled=!state.can_start||!state.transport_secure;refresh();}
  }
  function selectionControls(){
    const selectedNodes=(state?.nodes||[]).filter(node=>picks.has(node.id)?picks.get(node.id):node.selected!==false);
    el('fleetSelectionCount').textContent=' Выбрано: '+selectedNodes.length;
    el('fleetSelectionSave').disabled=busy||!state?.selection_ready||!state?.transport_secure||!selectedNodes.length||!el('fleetEmptyConfirm').checked;
    for(const id of ['fleetSelectAll','fleetSelectPrepared'])el(id).disabled=busy||!state?.selection_ready||!state?.transport_secure;
  }
  listen(el('fleetNodes'),'change',event=>{const pick=event.target.closest('input[data-pick]');if(!pick||pick.disabled)return;picks.set(pick.dataset.pick,pick.checked);selectionControls();});
  listen(el('fleetEmptyConfirm'),'change',selectionControls);
  function choose(preparedOnly){for(const node of state?.nodes||[]){if(!node.selection_locked)picks.set(node.id,!preparedOnly);}
    listSignature='';if(state)render(state);}
  listen(el('fleetSelectAll'),'click',()=>choose(false));
  listen(el('fleetSelectPrepared'),'click',()=>choose(true));
  listen(el('fleetSelectionSave'),'click',()=>{const router_ids=(state?.nodes||[]).filter(node=>picks.has(node.id)?picks.get(node.id):node.selected!==false).map(node=>node.id);
    action('/selection',{router_ids,empty_confirmed:el('fleetEmptyConfirm').checked},()=>{picks.clear();el('fleetEmptyConfirm').checked=false;listSignature='';});});
  listen(document,'click',event=>{const opener=event.target.closest('[data-fleet-open]');if(opener){event.preventDefault();open();}});
  listen(el('fleetNodes'),'click',event=>{const button=event.target.closest('button[data-node]');if(busy||!button||button.disabled)return;const node=state.nodes.find(node=>node.id===button.dataset.node);if(!node)return;clearEditor();selected=node.id;el('fleetEditorTitle').textContent='SSH-доступ: '+(node.name||node.id);el('fleetEditor').hidden=false;el('fleetPassword').focus({preventScroll:true});el('fleetEditor').scrollIntoView({block:'nearest'});});
  listen(el('fleetClose'),'click',close);listen(el('fleetCancel'),'click',clearEditor);
  listen(root,'click',event=>{if(event.target===root)close();});
  listen(document,'keydown',event=>{
    if(root.hidden)return;if(event.key==='Escape'){event.preventDefault();close();}
    if(event.key==='Tab'){const focusable=Array.from(root.querySelectorAll('button:not(:disabled),input:not(:disabled),textarea:not(:disabled)')).filter(item=>item.getClientRects().length);const first=focusable[0],last=focusable.at(-1);if(event.shiftKey&&document.activeElement===first){event.preventDefault();last?.focus();}else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first?.focus();}}
  });
  listen(el('fleetHostKey'),'input',fingerprint);
  listen(el('fleetTrust'),'change',()=>{el('fleetSave').disabled=busy||!el('fleetTrust').checked;});
  listen(el('fleetObserve'),'click',()=>{if(!selected)return;const ident=selected;action('/host-key',{router_id:ident},async data=>{if(selected!==ident)return;el('fleetHostKey').value=data.host_key;await fingerprint();});});
  listen(el('fleetEditor'),'submit',event=>{event.preventDefault();if(!selected||!el('fleetTrust').checked||busy)return;const data={router_id:selected,password:el('fleetPassword').value,host_key:el('fleetHostKey').value.trim()};action('/access',data,()=>{clearEditor();});});
  listen(el('fleetRefresh'),'click',refresh);listen(el('fleetResume'),'click',()=>action('/start',{},()=>{}));
  listen(el('fleetRecover'),'click',()=>action('/recover',{},()=>{}));
  listen(window,'pagehide',()=>{stopped=true;clearTimeout(timer);pollRequest?.abort();actionRequest?.abort();clearEditor();});
  listen(window,'pageshow',()=>{stopped=false;refresh();});
  listen(document,'visibilitychange',()=>{if(document.hidden){clearTimeout(timer);timer=null;pollRequest?.abort();}else refresh();});
  const elapsedTimer=setInterval(()=>{if(!root.hidden&&!document.hidden)updateElapsed();},1000);
  window.__hubFleetPanelV1={root,refresh,destroy(){stopped=true;clearTimeout(timer);clearInterval(elapsedTimer);pollRequest?.abort();actionRequest?.abort();life.abort();clearEditor();document.body.classList.remove('hubFleetOpen');}};
  refresh();
})();
</script>'''


def dispatch_post(handler,path):
    if path not in {AGENT_PATH,OWNER_PATH+'/access',OWNER_PATH+'/start',OWNER_PATH+'/host-key',OWNER_PATH+'/selection',OWNER_PATH+'/recover'}: return False
    try:
        if path==AGENT_PATH:
            if not https(handler): raise RequestError(403,'Для подтверждения агента нужен HTTPS.')
            origin(handler)
            data=receipt(read_json(handler,4096))
            header=handler.headers.get('Authorization','')
            credential=header[7:] if header.startswith('Bearer ') else ''
            with handler.app.conn() as conn:
                # The callback resolves only known, current registry instances.
                row=handler.app.fleet_router(conn,data['router_id'])
                try:
                    result=handler.app.fleet.exchange(row,data,credential,handler.app.fleet_token,
                                                       handler.app.fleet_budget.admit)
                except PermissionError:
                    raise RequestError(401,'Неверные учётные данные миграции роутера.') from None
            handler.send_json(200,result)
        else:
            if not handler.require_owner(json_mode=True): return True
            if not https(handler): raise RequestError(403,'Для управления переходом и передачи SSH-пароля нужен HTTPS.')
            origin(handler)
            csrf=handler.headers.get('X-Migration-CSRF','')
            if not secrets.compare_digest(csrf,handler.app.fleet_csrf):
                raise RequestError(403,'Обновите страницу и повторите действие.')
            data=read_json(handler,8192)
            if path.endswith('/start'):
                if data: raise RequestError(400,'Продолжение перехода не принимает параметры.')
                if not getattr(handler.app,'fleet_controls_enabled',lambda:False)():
                    raise RequestError(503,'Переходный установщик ещё закрыт. Рабочие роутеры сохранены.')
                if not handler.app.fleet_start(): raise RequestError(409,'Переход сейчас нельзя продолжить.')
                handler.send_json(200,{'ok':True,**handler.app.fleet.snapshot()})
                return True
            gate=getattr(handler.app,'fleet_access_ready',None)
            if gate is not None and not gate():
                raise RequestError(409,'Завершается проверка обновления Hub. Передача доступа к роутерам пока недоступна.')
            if path.endswith('/recover'):
                if data:raise RequestError(400,'Возврат к подготовке не принимает параметры.')
                if not getattr(handler.app,'fleet_controls_enabled',lambda:False)():raise RequestError(503,'Восстановление пока недоступно.')
                try:value=handler.app.fleet_recover()
                except ValueError as error:raise RequestError(409,str(error)) from None
                handler.send_json(200,{'ok':True,**value});return True
            if path.endswith('/selection'):
                if not getattr(handler.app,'fleet_controls_enabled',lambda:False)():
                    raise RequestError(503,'Выбор роутеров сейчас недоступен.')
                if set(data)!={'router_ids','empty_confirmed'}:
                    raise RequestError(400,'Неверный формат выбора роутеров.')
                try: value=handler.app.fleet_set_selection(data['router_ids'],data['empty_confirmed'])
                except ValueError as error: raise RequestError(409,str(error)) from None
                handler.send_json(200,{'ok':True,**value})
                return True
            if path.endswith('/host-key'):
                if set(data)!={'router_id'} or not isinstance(data.get('router_id'),str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}',data['router_id']):
                    raise RequestError(400,'Неверный ID роутера.')
                if not getattr(handler.app,'fleet_controls_enabled',lambda:False)():
                    raise RequestError(503,'Проверка SSH-доступа пока недоступна.')
                try: value=handler.app.fleet_host_key(data['router_id'])
                except ValueError as error: raise RequestError(409,str(error)) from None
                except (OSError,TimeoutError): raise RequestError(409,'SSH роутера не отвечает. Рабочие настройки сохранены; проверьте туннель или укажите заранее сверенный ключ.') from None
                handler.send_json(200,{'ok':True,**value})
                return True
            if set(data)!={'router_id','password','host_key'} or not isinstance(data.get('router_id'),str):
                raise RequestError(400,'Неверный формат данных доступа.')
            try: handler.app.fleet.set_access(data['router_id'],data['password'],data['host_key'])
            except ValueError as error: raise RequestError(409,str(error)) from None
            handler.send_json(200,{'ok':True,**handler.app.fleet.snapshot()})
    except RequestError as error: reply_error(handler,error)
    except Exception:
        # Neither tracebacks nor exception text may reflect SSH passwords,
        # authorization headers, private profiles or registry credentials.
        handler.send_json(503,{'ok':False,'error':'Состояние перехода временно недоступно; рабочий профиль сохранён.'})
    return True
