/** Actual Chromium DOM, interaction and polling tests against a disposable Hub.
 * Set NODE_PATH or OWRT_PLAYWRIGHT_MODULE to the installed Playwright package.
 */
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {spawn,execFileSync} from 'node:child_process';
import {readFileSync,mkdirSync,existsSync} from 'node:fs';
import {dirname,resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {once} from 'node:events';

const require=createRequire(import.meta.url);
const {chromium}=require(process.env.OWRT_PLAYWRIGHT_MODULE||'playwright');
const root=resolve(dirname(fileURLToPath(import.meta.url)),'..');
const output=resolve(root,'.test-output/security-audit');mkdirSync(output,{recursive:true});
const python=process.env.OWRT_TEST_PYTHON||'python';
const source=execFileSync(python,['-c',"import re;from vps.hub_fleet_api import panel_html;print(re.search(r'<script id=\"hub-fleet-controller\">(.*?)</script>',panel_html(),re.S)[1])"],{cwd:root,encoding:'utf8'});
const child=spawn(python,['-W','ignore::SyntaxWarning','-m','tests.fleet_panel_fixture'],{cwd:root,stdio:['ignore','pipe','pipe']});
let fixtureErrors='';child.stderr.on('data',part=>fixtureErrors+=part);
const address=await new Promise((resolvePromise,reject)=>{
  let buffer='';const timer=setTimeout(()=>reject(new Error('Fixture did not start: '+fixtureErrors)),30000);
  child.once('exit',code=>{clearTimeout(timer);reject(new Error('Fixture stopped '+code+': '+fixtureErrors));});
  child.stdout.on('data',part=>{buffer+=part;const line=buffer.split('\n')[0];try{const data=JSON.parse(line);clearTimeout(timer);resolvePromise(data.url);}catch(_){}});
});
let browser,context,page;
// Chromium treats loopback as secure; APIRequestContext correctly declines a
// Secure cookie on HTTP. This known fixture session is never a real Hub token.
const fixtureHeaders={Cookie:'owrt_remote_session=session-test'};
try{
  const channel=existsSync(chromium.executablePath())?{}:{channel:'msedge'};
  browser=await chromium.launch({headless:true,...channel});
  context=await browser.newContext({viewport:{width:1280,height:900}});
  page=await context.newPage();const errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.goto(address,{waitUntil:'domcontentloaded'});
  await page.locator('#fleetDialog').waitFor({state:'visible'});
  await page.waitForFunction(()=>document.getElementById('fleetNodes').children.length===8);
  assert.equal(await page.locator('#fleetNodes img').count(),0,'Router names must stay text');
  assert.equal(await page.evaluate(()=>window.fixtureInjected),undefined);
  await page.screenshot({path:resolve(output,'fleet-panel-desktop.png'),fullPage:false});
  const first=page.locator('#fleetNodes button[data-node]').first();await first.click();
  await page.locator('#fleetPassword').fill('test-only-ssh-password');
  await page.locator('#fleetObserve').click();
  await page.waitForFunction(()=>document.getElementById('fleetFingerprint').textContent.startsWith('SHA256:'));
  assert.equal(await page.locator('#fleetPassword').inputValue(),'test-only-ssh-password','Observing a key must not erase the typed password');
  assert.equal(await page.locator('#fleetTrust').isChecked(),false);
  assert.equal(await page.locator('#fleetSave').isDisabled(),true);
  await page.locator('#fleetTrust').check();
  await page.locator('#fleetSave').dblclick();
  await page.locator('#fleetEditor').waitFor({state:'hidden'});
  assert.equal(await page.locator('#fleetPassword').inputValue(),'');
  const metrics=async()=>{const response=await page.request.get(new URL('/preview/metrics',address).href,{headers:fixtureHeaders});const value=await response.json();assert.equal(response.status(),200,JSON.stringify(value));return value;};
  assert.equal((await metrics()).access_posts,1,'Double click must not duplicate credential delivery');
  await page.locator('#fleetResume').click();
  await page.waitForTimeout(250);
  assert.equal((await metrics()).start_posts,1);
  await page.locator('#fleetSelectPrepared').click();
  assert.equal(await page.locator('#fleetNodes input[data-pick]:checked').count(),0);
  await page.locator('#fleetNodes input[data-pick]').first().check();
  await page.locator('#fleetEmptyConfirm').check();
  await page.waitForTimeout(3200);
  assert.equal(await page.locator('#fleetNodes input[data-pick]:checked').count(),1,'Polling must retain unsaved selection');
  await page.locator('#fleetSelectionSave').click();
  await page.waitForFunction(()=>document.getElementById('fleetCounts').textContent.includes('Пропущено 7'));
  assert.equal(await page.locator('#fleetNodes').getByText('Пропущен — пустая карточка',{exact:true}).count(),7);
  for(let i=0;i<8;i++)await page.addScriptTag({content:source});
  await page.waitForTimeout(3500);
  const snapshot=await metrics();
  assert.equal(snapshot.get_max,1,'Reinitialization must reuse the same in-flight poll');
  assert.ok(snapshot.get_count<12,'Repeated initialization must not create polling loops');
  await page.locator('#fleetClose').click();await page.locator('#fleetNotice [data-fleet-open]').click();
  await page.locator('#fleetDialog').waitFor({state:'visible'});
  await page.request.post(new URL('/preview/control',address).href,{headers:fixtureHeaders,data:{fail_reads:true}});
  await page.locator('#fleetRefresh').click();
  await page.getByText('Тестовый обрыв сети',{exact:true}).waitFor();
  await page.request.post(new URL('/preview/control',address).href,{headers:fixtureHeaders,data:{fail_reads:false}});
  await page.locator('#fleetRefresh').click();
  await page.waitForFunction(()=>document.getElementById('fleetError').textContent==='');
  await page.setViewportSize({width:390,height:844});
  await page.locator('#fleetNodes button[data-node]').first().click();
  assert.equal(await page.evaluate(()=>{
    const card=document.querySelector('#fleetDialog .fleetCard').getBoundingClientRect();
    return !!document.elementFromPoint(card.x+30,innerHeight/2)?.closest('#fleetDialog');
  }),true,'Sidebar must not cover the modal on mobile');
  await page.screenshot({path:resolve(output,'fleet-panel-mobile.png'),fullPage:false});
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,'Mobile layout must not overflow horizontally');
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#fleetDialog').isHidden(),true);
  assert.equal(await page.locator('#fleetPassword').inputValue(),'');
  await page.locator('#fleetNotice [data-fleet-open]').click();
  await page.request.post(new URL('/preview/control',address).href,{headers:fixtureHeaders,data:{phase:'failed'}});
  await page.locator('#fleetRefresh').click();
  await page.locator('#fleetRecover').waitFor({state:'visible'});
  await page.locator('#fleetRecover').click();
  await page.waitForFunction(()=>document.getElementById('fleetNoticeDetail').textContent.includes('сохраните выбор'));
  assert.equal(await page.locator('#fleetSelection').isVisible(),true);
  await page.request.post(new URL('/preview/control',address).href,{headers:fixtureHeaders,data:{phase:'complete'}});
  await page.getByText('Переход завершён',{exact:true}).waitFor();
  assert.equal(await page.locator('#fleetResume').isDisabled(),true);
  await page.request.post(new URL('/preview/control',address).href,{headers:fixtureHeaders,data:{prepared_parallel:true}});
  await page.locator('#fleetRefresh').click();
  await page.waitForFunction(()=>document.getElementById('fleetSelectPrepared').disabled===false);
  await page.locator('#fleetSelectPrepared').click();
  assert.equal(await page.locator('#fleetNodes input[data-pick]:checked').count(),8);
  await page.locator('#fleetNodes input[data-pick]').nth(6).uncheck();
  await page.locator('#fleetNodes input[data-pick]').nth(7).uncheck();
  assert.equal(await page.locator('.fleetEmptyTrust').isVisible(),false,'Working prepared nodes are not empty cards');
  assert.equal(await page.locator('#fleetSelectionSave').isEnabled(),true);
  await page.locator('#fleetSelectionSave').click();
  await page.getByText('Отложен — текущее подключение сохранено',{exact:true}).first().waitFor();
  assert.equal(await page.locator('#fleetNodes input[data-pick]:checked').count(),6);
  assert.equal(await page.locator('#fleetNodes input[data-pick]:disabled').count(),0);
  await page.screenshot({path:resolve(output,'fleet-panel-prepared-selection.png'),fullPage:false});
  await page.request.post(new URL('/preview/control',address).href,{headers:fixtureHeaders,data:{completed_count:6}});
  await page.locator('#fleetRefresh').click();
  await page.waitForFunction(()=>document.getElementById('fleetTotals').textContent.includes('Переведено на TLS: 6 из 8'));
  assert.equal(await page.locator('#fleetCounts').innerText(),'Текущий выбор: 0 · Подготовлено: 0 · Подтверждено: 0 · Отложено: 2');
  assert.equal(await page.locator('#fleetProgress').getAttribute('value'),'6');
  const deleted=await page.locator('#fleetNodes input[data-pick]').last().getAttribute('data-pick');
  await page.request.post(new URL('/preview/control',address).href,{headers:fixtureHeaders,data:{delete_router:deleted}});
  await page.locator('#fleetRefresh').click();
  await page.waitForFunction(()=>document.getElementById('fleetNodes').children.length===7);
  assert.equal(await page.locator('#fleetNodes input[data-pick="'+deleted+'"]').count(),0);
  assert.match(await page.locator('#fleetTotals').innerText(),/Переведено на TLS: 6 из 7/);
  await page.screenshot({path:resolve(output,'fleet-panel-overall-progress.png'),fullPage:false});
  await page.request.post(new URL('/preview/control',address).href,{headers:fixtureHeaders,data:{completed_count:8,phase:'complete'}});
  await page.locator('#fleetRefresh').click();
  await page.getByText('Переход завершён',{exact:true}).waitFor();
  assert.equal(await page.locator('#fleetNotice').isHidden(),true);
  assert.equal(await page.locator('#fleetSelection').isHidden(),true);
  assert.equal(await page.locator('#fleetCounts').innerText(),'');
  assert.match(await page.locator('#fleetTotals').innerText(),/Переведено на TLS: 7 из 7 · Осталось: 0/);
  assert.deepEqual(errors,[]);
  console.log('FLEET_PANEL_BROWSER_OK: real DOM, trust confirmation, password cleanup, eight reinits, one poll, network recovery, mobile and completion');
  console.log(JSON.stringify(await metrics()));
}catch(error){
  if(page){
    console.error('BROWSER_ERRORS',await page.locator('#fleetDialog').innerText().catch(()=>''),fixtureErrors);
    await page.screenshot({path:resolve(output,'fleet-panel-failure.png')}).catch(()=>{});
  }
  throw error;
}finally{
  try{if(page)await page.request.post(new URL('/preview/stop',address).href,{headers:fixtureHeaders,data:{}});}catch(_){}
  if(browser)await browser.close();
  if(child.exitCode===null){await Promise.race([once(child,'exit'),new Promise(resolvePromise=>setTimeout(resolvePromise,3000))]);if(child.exitCode===null)child.kill();}
}
