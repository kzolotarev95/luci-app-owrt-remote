const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),{spawn}=require('node:child_process');
const {chromium}=require(process.env.OWRT_PLAYWRIGHT_MODULE||'playwright');
const output=path.resolve('.test-output/router-csv-ui');fs.mkdirSync(output,{recursive:true});
(async()=>{
 const server=spawn('python',['-u','-m','tests.file_manager_fixture'],{stdio:['pipe','pipe','pipe'],env:{...process.env,PYTHONIOENCODING:'utf-8'}});let startup='',stderr='';server.stderr.on('data',d=>stderr+=d);
 const config=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error(stderr)),25000);server.stdout.on('data',d=>{startup+=d;const line=startup.split('\n').find(v=>v.startsWith('{'));if(line){clearTimeout(timer);resolve(JSON.parse(line));}});});
 const browser=await chromium.launch({headless:true,channel:'chrome'});
 try{
  for(const language of ['ru','en','ar'])for(const width of [1440,390]){
   const context=await browser.newContext({viewport:{width,height:900},acceptDownloads:true});await context.addCookies([{name:'owrt_remote_session',value:config.cookie,url:config.url},{name:'owrt_hub_language',value:language,url:config.url}]);
   const page=await context.newPage();await page.goto(config.url+'/');await page.locator('.hub-language-toggle').first().waitFor({state:'attached'});
   if(width<681){await page.locator('.hubSidebarMenuButton').click();}
   if(!await page.locator('#hubManagementSection').evaluate(el=>el.open))await page.locator('#hubManagementSection>summary').click();
   await page.locator('[data-hub-action=add]').filter({visible:true}).first().click();
   const panel=page.locator('#routerCsvPanel'),toggle=page.locator('#routerCsvToggle');assert.equal(await panel.isVisible(),false);
   assert.equal(await page.locator('#routerForm').evaluate(el=>el.firstElementChild.id),'routerCsvToggle');
   await page.screenshot({path:path.join(output,`toolbar-${width}-${language}.png`)});
   await toggle.click();await panel.waitFor();await page.waitForTimeout(160);assert.equal(await panel.locator('summary,details').count(),0);
   const dialog=page.locator('#hubShellDialog[data-view="router-csv"] .hubShellDialogCard'),modal=await dialog.boundingBox();
   assert(modal.width<=440&&modal.height<300,'compact CSV modal');assert(Math.abs(modal.x+modal.width/2-width/2)<2&&Math.abs(modal.y+modal.height/2-450)<2,'CSV modal centered');
   await page.keyboard.press('Escape');assert.equal(await panel.isVisible(),false);assert(await toggle.evaluate(el=>el===document.activeElement));
   await toggle.click();await panel.waitFor();await page.waitForTimeout(160);
   assert(await panel.locator('#routerCsvImport').isVisible());assert(await panel.locator('#routerCsvExport').isVisible());
   const bounds=await panel.boundingBox();assert(bounds.width<=440&&bounds.height<260,'compact CSV controls');
   const buttonText=await panel.locator('#routerCsvExport').textContent();assert.equal(buttonText,language==='ru'?'Экспортировать':language==='en'?'Export':'تصدير');
   await page.screenshot({path:path.join(output,`csv-${width}-${language}.png`)});
   const download=page.waitForEvent('download');await panel.locator('#routerCsvExport').click();const file=await download;assert.equal(file.suggestedFilename(),'owrt-hub-routers.csv');
   const target=path.join(output,`routers-${width}-${language}.csv`);await file.saveAs(target);const csv=fs.readFileSync(target,'utf8');assert(csv.startsWith('\ufeffid,name,role,vps_host,admin_host,admin_port,ssh_host,ssh_port'));assert(csv.includes('Aivis 2 Main'));
   await panel.locator('#routerCsvFile').setInputFiles({name:'example.csv',mimeType:'text/csv',buffer:Buffer.from(`id,name,role,vps_host\ncsv-${language}-${width},Imported ${language},node,hub.example\n`)});
   await page.locator('#hubShellDialogClose').click();assert.equal(await panel.isVisible(),false);await toggle.click();await panel.waitFor();
   assert.equal(await panel.locator('#routerCsvFile').evaluate(el=>el.files[0]?.name),'example.csv','selected file survives closing and reopening');
   await Promise.all([page.waitForNavigation({waitUntil:'domcontentloaded'}),panel.locator('#routerCsvImport').click()]);
   const imported=await page.evaluate(async()=>{const r=await fetch('/api/routers');return (await r.json()).routers;});assert(imported.some(r=>r.id===`csv-${language}-${width}`&&r.entry_port>0&&r.ssh_entry_port>0));
   await page.goto(config.url+'/donate/');await page.waitForTimeout(80);assert.equal(await page.locator('.hub-language-toggle').count(),0);assert.equal(await page.locator('html').getAttribute('lang'),language);
   const card=await page.locator('.donateCard').boundingBox();assert(Math.abs(card.x+card.width/2-width/2)<2,'donation card centered horizontally');if(card.height<850)assert(Math.abs(card.y+card.height/2-450)<2,'donation card centered vertically');
   await page.screenshot({path:path.join(output,`donate-${width}-${language}.png`)});
   for(const route of ['/file-manager/main/','/router-updates/','/router/main/xray-control','/router/main/notes','/ssh-key-manual/',`/ssh/csv-${language}-${width}/`]){await page.goto(config.url+route);await page.waitForTimeout(80);assert.equal(await page.locator('.hub-language-toggle').count(),0,route+' must use the saved language without another picker');assert.equal(await page.locator('html').getAttribute('lang'),language);}
   await context.clearCookies({name:'owrt_remote_session'});await page.goto(config.url+'/login');await page.locator('.hub-language-toggle').waitFor();assert.equal(await page.locator('.hub-language-toggle').count(),1);
   await context.close();
  }
 }finally{await browser.close();server.stdin.end('stop\n');setTimeout(()=>server.kill(),1000).unref();}
 console.log('ROUTER_CSV_AND_LANGUAGE_SCOPE_UI_OK');
})().catch(e=>{console.error(e);process.exitCode=1;});
