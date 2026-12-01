const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),{spawn}=require('node:child_process');
const {chromium}=require(process.env.OWRT_PLAYWRIGHT_MODULE||'playwright');
const output=path.resolve('.test-output/hub-language-login');fs.mkdirSync(output,{recursive:true});
(async()=>{
 const server=spawn('python',['-u','-m','tests.file_manager_fixture'],{stdio:['pipe','pipe','pipe'],env:{...process.env,PYTHONIOENCODING:'utf-8'}});let startup='',stderr='';server.stderr.on('data',d=>stderr+=d);
 const config=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error(stderr)),25000);server.stdout.on('data',d=>{startup+=d;const line=startup.split('\n').find(v=>v.startsWith('{'));if(line){clearTimeout(timer);resolve(JSON.parse(line));}});});
 const browser=await chromium.launch({headless:true,channel:'chrome'});
 const layout=page=>page.evaluate(()=>{const frame=document.querySelector('.loginFrame').getBoundingClientRect();return {x:scrollX,y:scrollY,height:document.documentElement.scrollHeight,width:document.documentElement.scrollWidth,frame:{x:frame.x,y:frame.y,width:frame.width,height:frame.height}};});
 try{
  for(const viewport of [{width:1440,height:900},{width:390,height:844},{width:844,height:390}])for(const language of ['ru','en','ar']){
   const context=await browser.newContext({viewport});await context.addCookies([{name:'owrt_hub_language',value:language,url:config.url}]);
   const page=await context.newPage();await page.goto(config.url+'/login');await page.locator('.hub-language-toggle').waitFor();
   for(const effects of ['1','0']){
    await page.evaluate(value=>document.documentElement.dataset.hubSharedEffects=value,effects);
    const before=await layout(page),button=await page.locator('.hub-language-toggle').boundingBox();await page.locator('.hub-language-toggle').click();
    const menu=page.locator('.hub-language-menu:visible'),bounds=await menu.boundingBox();
    assert.deepEqual(await layout(page),before,'opening the language menu moves the login form or scrolls the page');
    assert.equal(await page.locator('.hub-language-portal').evaluate(el=>getComputedStyle(el).position),'fixed');
    assert(bounds.x>=8&&bounds.x+bounds.width<=viewport.width-8+.1,'horizontal menu bounds');
    assert(bounds.y>=8&&bounds.y+bounds.height<=viewport.height-8+.1,'vertical menu bounds');
    assert(Math.abs(bounds.y-(button.y+button.height+7))<1||Math.abs(bounds.y+bounds.height+7-button.y)<1,'menu stays beside its button');
    assert.equal(await menu.getByRole('menuitemradio').count(),3);
    if(effects==='1')await page.screenshot({path:path.join(output,`login-${viewport.width}-${language}.png`)});
    await page.keyboard.press('Escape');assert.equal(await menu.count(),0);
   }
   const next=language==='ru'?'en':language==='en'?'ar':'ru';await page.locator('.hub-language-toggle').click();
   await Promise.all([page.waitForNavigation({waitUntil:'domcontentloaded'}),page.locator(`.hub-language-option[data-language="${next}"]`).filter({visible:true}).click()]);
   assert.equal(await page.locator('html').getAttribute('lang'),next);assert.equal(await page.evaluate(()=>scrollX),0);
   await context.close();
  }
 }finally{await browser.close();server.stdin.end('stop\n');setTimeout(()=>server.kill(),1000).unref();}
 console.log('HUB_LANGUAGE_LOGIN_POSITION_OK');
})().catch(e=>{console.error(e);process.exitCode=1;});
