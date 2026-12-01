const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {execFileSync} = require('node:child_process');
const {chromium} = require(process.env.OWRT_PLAYWRIGHT_MODULE || 'playwright');
const output=path.resolve('.test-output/v126-ui');fs.mkdirSync(output,{recursive:true});
execFileSync(process.env.TEST_PYTHON || 'python',['tests/test_vps_resources.py','--export-preview',output],{env:{...process.env,PYTHONIOENCODING:'utf-8'}});
const html=fs.readFileSync(path.join(output,'dashboard.html'),'utf8');
(async()=>{
 const browser=await chromium.launch({headless:true,channel:process.env.OWRT_CHROMIUM_CHANNEL || 'chrome'});
 try{
  for(const width of [390,1366]){
   const page=await browser.newPage({viewport:{width,height:900},isMobile:width<700});
   const errors=[],requests=[];page.on('pageerror',e=>errors.push(e.message));
   await page.route('**/*',async route=>{
    const url=new URL(route.request().url());requests.push(url.pathname);
    if(url.pathname==='/')return route.fulfill({contentType:'text/html; charset=utf-8',body:html});
    if(url.pathname==='/api/routers')return route.fulfill({json:{ok:true,routers:[]}});
    if(url.pathname==='/api/auth/meta')return route.fulfill({json:{ok:true,auth:{username:'owner',is_owner:true,can_add_router:true}}});
    if(url.pathname==='/api/notifications/wait')return route.fulfill({status:429,headers:{'Retry-After':'10'},json:{busy:true}});
    if(url.pathname==='/api/hub-update')return route.fulfill({json:{ok:true,checked:true,current_version:'v126',available:false,job:{}}});
    if(url.pathname.startsWith('/api/'))return route.fulfill({json:{ok:true}});
    return route.fulfill({status:404,body:''});
   });
   await page.goto('http://127.0.0.1:9999/',{waitUntil:'domcontentloaded'});
   await page.waitForTimeout(1000);
   assert(await page.locator('body').textContent().then(s=>s.includes('v126')));
   assert.equal(await page.locator('[data-fleet-open],#fleetDialog').count(),0);
   assert(!await page.locator('body').textContent().then(s=>s.includes('Защита роутеров')||s.includes('Подготовка роутеров')));
   assert(!requests.some(s=>s.includes('migration')));
   assert.deepEqual(errors,[]);
   await page.screenshot({path:path.join(output,'dashboard-'+width+'.png'),fullPage:true});
   await page.close();
  }
 }finally{await browser.close();}
 console.log('V126_BROWSER_OK: desktop/mobile, no transition controls or polling');
})().catch(e=>{console.error(e);process.exit(1);});
