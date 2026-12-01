const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),{spawn}=require('node:child_process');
const {chromium}=require(process.env.OWRT_PLAYWRIGHT_MODULE||'playwright');
const output=path.resolve('.test-output/hub-language-ui');fs.mkdirSync(output,{recursive:true});
for(const file of fs.readdirSync(output))if(file.endsWith('-untranslated.json'))fs.unlinkSync(path.join(output,file));
(async()=>{
 const server=spawn('python',['-u','-m','tests.file_manager_fixture'],{stdio:['pipe','pipe','pipe'],env:{...process.env,PYTHONIOENCODING:'utf-8'}});let startup='',stderr='';server.stderr.on('data',d=>stderr+=d);
 const config=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error(stderr)),25000);server.stdout.on('data',d=>{startup+=d;const line=startup.split('\n').find(v=>v.startsWith('{'));if(line){clearTimeout(timer);resolve(JSON.parse(line));}});});
 const browser=await chromium.launch({headless:true,channel:'chrome'});
 try{
  for(const language of process.env.HUB_LANG_MOBILE_ONLY?[]:['en','ar','ru']){
   const context=await browser.newContext({viewport:{width:1440,height:1000}});await context.addCookies([{name:'owrt_remote_session',value:config.cookie,url:config.url},{name:'owrt_hub_language',value:language,url:config.url}]);
   const page=await context.newPage(),errors=[];page.on('pageerror',e=>{errors.push(e.message);console.log('LANGUAGE_PAGE_ERROR',e.message);});await page.goto(config.url+'/');await page.locator('.hub-language-toggle').first().waitFor();await page.waitForTimeout(500);
   assert.equal(await page.locator('html').getAttribute('lang'),language);assert.equal(await page.locator('html').getAttribute('dir'),language==='ar'?'rtl':'ltr');
   assert.equal(await page.locator('#routerFormWrap').isVisible(),false);
   await page.locator('#hubWorkspaceSection').evaluate(el=>el.open=true);await page.locator('#hubManagementSection').evaluate(el=>el.open=true);await page.locator('#hubSettingsSection').evaluate(el=>el.open=true);
   await page.screenshot({path:path.join(output,'dashboard-'+language+'.png'),fullPage:true});
   const audit=async name=>{const strings=await page.evaluate(()=>{const out=new Set(),walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);while(walker.nextNode()){const n=walker.currentNode,p=n.parentElement;if(!p||p.closest('script,style,pre,code,textarea,.xterm,.hub-language,[translate=no],.routerNameGradient,.name,.fm-router-label,.device')||!p.getClientRects().length||getComputedStyle(p).visibility==='hidden')continue;const t=n.nodeValue.trim();if(/[А-Яа-яЁё]/.test(t))out.add(t);}return [...out];});fs.writeFileSync(path.join(output,name+'-'+language+'-untranslated.json'),JSON.stringify(strings,null,2));assert.deepEqual(strings,[],name+' has untranslated UI in '+language);};
   if(language!=='ru')await audit('dashboard');
   await page.evaluate(()=>{for(const cls of ['routerNameGradient','noteBody']){const node=document.createElement('span');node.className=cls+' language-user-data-test';node.textContent='Сохранить';document.body.append(node);}const editor=document.createElement('textarea');editor.id='language-user-file-test';editor.value='Настройки пользователя\noption test сохранить';document.body.append(editor);});await page.waitForTimeout(30);
   assert.deepEqual(await page.locator('.language-user-data-test').allTextContents(),['Сохранить','Сохранить']);assert.equal(await page.locator('#language-user-file-test').inputValue(),'Настройки пользователя\noption test сохранить');await page.locator('.language-user-data-test,#language-user-file-test').evaluateAll(nodes=>nodes.forEach(node=>node.remove()));
   await page.evaluate(()=>{for(const [id,text] of [['custom','Настройки'],['','Без группы']]){const b=document.createElement('button');b.className='routerGroupChoice language-group-data-test';b.dataset.routerGroupChoice=id;b.textContent=text;document.body.append(b);}});await page.waitForTimeout(30);assert.equal(await page.locator('[data-router-group-choice=custom]').textContent(),'Настройки');if(language!=='ru')assert.notEqual(await page.locator('.language-group-data-test[data-router-group-choice=""]').textContent(),'Без группы');await page.locator('.language-group-data-test').evaluateAll(nodes=>nodes.forEach(node=>node.remove()));
   for(const action of ['groups','access','design','add','vps-xray']){
    await page.locator('[data-hub-action="'+action+'"]').filter({visible:true}).first().click();await page.waitForTimeout(80);
    if(language!=='ru')await audit('dialog-'+action);
    await page.keyboard.press('Escape');
    await page.locator('#hubShellDialogClose').evaluate(el=>{if(el.getClientRects().length)el.click();});
    if(action==='add')await page.locator('[data-hub-action=add]').filter({visible:true}).first().click();
   }
   if(language!=='ru'){
    for(const problem of ['ssh','xray','no internet','502','empty card','config','memory','الطرفية','الشبكة']){await page.evaluate(problem=>{setDiagnosticDraft('main',{problems:problem,works:'Сохранить пользовательский текст',tried:'Настройки пользователя'});openDiagnosticPanel('main');},problem);await page.waitForTimeout(50);await audit('diagnostic-'+problem.replace(/\W/g,'-'));}
    await page.evaluate(()=>closeDiagnosticPanel());
   }
   await page.evaluate(()=>scrollTo(0,0));await page.locator('.hub-language-toggle').first().click();
   const menu=page.locator('.hub-language-menu:visible');assert.equal(await menu.getByRole('menuitemradio').count(),3);const bounds=await menu.boundingBox();assert(bounds.x>=0&&bounds.x+bounds.width<=1440);
   assert.equal(await menu.locator('svg.hub-language-flag').count(),3);await page.screenshot({path:path.join(output,'language-menu-'+language+'.png')});await page.keyboard.press('Escape');
   await page.locator('#hubFileManager').click();await page.screenshot({path:path.join(output,'file-picker-'+language+'.png')});if(language!=='ru')await audit('file-picker');await page.getByRole('dialog').locator('.fm-modalhead button').click();
   for(const [name,route] of [['files','/file-manager/main/'],['updates','/router-updates/'],['xray','/router/main/xray-control'],['notes','/router/main/notes'],['donate','/donate/'],['ssh-key','/ssh-key-manual/']]){await page.goto(config.url+route);await page.waitForTimeout(300);if(language!=='ru')await audit(name);await page.screenshot({path:path.join(output,name+'-'+language+'.png')});}
   await context.clearCookies({name:'owrt_remote_session'});await page.goto(config.url+'/login');await page.waitForTimeout(200);if(language!=='ru')await audit('login');await page.screenshot({path:path.join(output,'login-'+language+'.png')});
   await page.goto(config.url+'/login');await page.locator('.hub-language-toggle').filter({visible:true}).click();const next=language==='en'?'ar':language==='ar'?'ru':'en';
   await Promise.all([page.waitForNavigation({waitUntil:'domcontentloaded'}),page.locator('.hub-language-option[data-language="'+next+'"]').filter({visible:true}).click()]);assert.equal(await page.locator('html').getAttribute('lang'),next);await page.reload({waitUntil:'domcontentloaded'});assert.equal(await page.locator('html').getAttribute('lang'),next);
   assert.deepEqual(errors,[]);await context.close();
  }
  for(const language of ['en','ar','ru']){const context=await browser.newContext({viewport:{width:390,height:844}});await context.addCookies([{name:'owrt_remote_session',value:config.cookie,url:config.url},{name:'owrt_hub_language',value:language,url:config.url}]);const page=await context.newPage();await page.goto(config.url+'/');await page.waitForTimeout(200);const overflow=await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth);if(overflow){console.log('OVERFLOW',language,await page.evaluate(()=>[...document.querySelectorAll('body *')].filter(el=>el.getBoundingClientRect().right>innerWidth+1||el.getBoundingClientRect().left< -1).slice(0,20).map(el=>({tag:el.tagName,id:el.id,cls:String(el.className),left:el.getBoundingClientRect().left,right:el.getBoundingClientRect().right,width:el.getBoundingClientRect().width,visibility:getComputedStyle(el).visibility}))));await page.screenshot({path:path.join(output,'overflow-'+language+'.png'),fullPage:true});}assert.equal(overflow,false,'mobile overflow '+language);await page.locator('.hubPhoneBrand .hub-language-toggle').click();const menu=page.locator('.hub-language-menu:visible');const bounds=await menu.boundingBox();assert(bounds.x>=0&&bounds.x+bounds.width<=390);await page.screenshot({path:path.join(output,'mobile-'+language+'.png'),fullPage:true});await context.close();}
  const nojs=await browser.newContext({javaScriptEnabled:false,viewport:{width:1366,height:900}});await nojs.addCookies([{name:'owrt_remote_session',value:config.cookie,url:config.url}]);const first=await nojs.newPage();await first.goto(config.url+'/');assert.equal(await first.locator('#routerFormWrap').isVisible(),false,'forms hidden before JS');await nojs.close();
 }finally{await browser.close();server.stdin.end('stop\n');setTimeout(()=>server.kill(),1000).unref();}
 console.log('HUB_LANGUAGE_BROWSER_AUDIT_DONE');
})().catch(e=>{console.error(e);process.exitCode=1;});
