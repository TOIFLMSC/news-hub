// Synthetic scroll, live counters and last-message times. Run from the repo root.
const {chromium}=require("playwright"),assert=require("node:assert/strict");
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function check(browser,width){
 const p=await browser.newPage({viewport:{width,height:800},timezoneId:"Europe/Moscow"});
 p.setDefaultTimeout(4000);
 const calls=new Map(),errors=[];
 p.on("pageerror",e=>errors.push(e.message));
 let revision=1;
 const now=Math.floor(Date.now()/1000);
 const names=["Музыкальная студия","Клуб программирования и технологий","Семья","Книги и авторы"];
 const list=Array.from({length:270},(_,i)=>({id:String(10+i),name:names[i%4]+" "+(i+1),date:now-i*600,
   preview:"Новые сообщения в обсуждении",forum:i===0,avatar:"face",unread:i===0?2:i%3===0?7:0}));
 await p.route('**/*',async route=>{
   const url=new URL(route.request().url()),path=url.pathname;
   const send=opts=>route.fulfill(opts).catch(()=>{});
   if(["/","/reader.js","/reader.css","/favicon.svg","/access.js","/access.css","/icon-180.png"].includes(path))
     return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
   if(path.startsWith("/media/avatar/")){
     calls.set(path,(calls.get(path)||0)+1);await sleep(12);
     return send({path:"news_hub/web/favicon.svg"});
   }
   let json={};
   if(path==="/session")json={session:"fake"};
   if(path==="/api/auth")json={state:"ready",sources:0,connection:"Ready"};
   if(path==="/api/chats"){
     const empty=url.searchParams.get('folder')==="archive";
     json={chats:empty?[]:list,folders:{},counts:{main:1},total:0,readRevision:1};
   }
   if(path==="/api/topics/10")json={topics:[{id:4,name:"Кино",unread:9,date:now}]};
   if(path==="/api/unread"){
     await sleep(75);
     json=Number(url.searchParams.get("after"))===revision?{readRevision:revision,changed:{}}:
       {readRevision:revision,changed:{"10":0},counts:{main:0},topics:{"10":{}},latest:{"10":{date:now-3600,preview:"Обновление"}}};
   }
   return send({json});
 });
 await p.goto("http://127.0.0.1:18902/#ticket=mock");
 await p.waitForSelector("#chats img.loaded");await sleep(650);
 const prefetched=calls.size;
 const visible=await p.evaluate(()=>[...document.querySelectorAll("#chats button")].filter(e=>e.getBoundingClientRect().top<innerHeight).length);
 const scroll=async y=>p.locator("#chats").evaluate((node,y)=>node.scrollTop=y,y);
 for(let n=0;n<26;n++){await scroll(n*710);await sleep(205)}
 await sleep(500);
 await scroll(0);await sleep(450);
 const first20=[...calls].filter(([key])=>Number(key.split("/")[3])<30).reduce((s,[,n])=>s+n-1,0);
 console.log({width,visible,prefetched,loaded:calls.size,first20Duplicates:first20,dates:await p.locator('#chats time').count()});
 assert(prefetched>visible+3&&prefetched<55);
 assert(calls.size>220);assert.equal(first20,0);
 await p.waitForSelector('#chats time');
 assert(await p.evaluate(()=>[...document.querySelectorAll("#chats button")].every(row=>{
    const b=row.querySelector("b").getBoundingClientRect(),t=row.querySelector("time").getBoundingClientRect();
    return b.right<=t.left&&t.right<=row.getBoundingClientRect().right&&row.scrollWidth<=row.clientWidth;
 })));
 const target=p.locator('[data-cid="10"]');
 await p.locator('[data-folder="archive"]').click();
 await p.waitForSelector('#chats .empty');
 await p.locator('[data-folder="main"]').click();
 await p.waitForSelector('[data-cid="10"] img.loaded');
 await sleep(200);
 assert.equal([...calls.values()].filter(n=>n>1).length,0);
 const old=await target.locator("time").getAttribute("datetime");
 await target.click();await p.waitForSelector("#threads em");
 revision=2;
 await p.waitForFunction(()=>!document.querySelector("#threads em")&&!document.querySelector('[data-cid="10"] em'));
 assert.notEqual(await target.locator("time").getAttribute("datetime"),old);
 assert.match(await target.textContent(),/Обновление/);
 assert.equal(await p.locator('[data-folder="main"] .folderCount').isVisible(),false);
 await p.locator("#threadBack").click();await p.locator("#news").click();await p.locator("#tg").click();
 await sleep(450);assert.equal(calls.get("/media/avatar/10/face"),1);
 assert.equal(await target.locator("em").count(),0);
 assert.deepEqual(errors,[]);
 await p.close();
}
(async()=>{
 const browser=await chromium.launch({channel:"chrome"});
 try{for(const w of [1280,375])await check(browser,w)}
 finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
