// Run with Playwright and Chrome from the repository root. No live media or votes.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");

async function check(browser,width,height){
  const page=await browser.newPage({viewport:{width,height},hasTouch:true,isMobile:true});
  page.setDefaultTimeout(4500);
  const errors=[],requests=[],votes=[];
  page.on("pageerror",e=>errors.push(e.message));
  const post=n=>({mid:String(n),source:"11",name:"Канал",published:1700000000+n,
    kind:"messageText",category:"tech",body:"Текст публикации",revision:1,
    menuStamp:"stamp"+n,proof:"proof"+n});
  const media={mime:"image/jpeg",width:600,height:2000};
  const part=n=>({...post(n),kind:"messagePhoto",media,body:""});
  const graph={kind:"media",mediaKind:"messagePhoto",media};
  const text="Длинная публикация. ".repeat(700);
  const album={...post(1),album:"100",parts:Array.from({length:10},(_,i)=>part(i+1))};
  const link={url:"https://example.org/",media:{mime:"image/gif",width:240,height:120,key:"1"}};
  const rich={...post(12),kind:"messageRichMessage",link,blocks:[
    graph,{kind:"paragraph",body:text},graph,
    {kind:"details",body:"Подробнее"},graph,{kind:"end"},
    {...graph,media:{...media,spoiler:true}},
    {...graph,mediaKind:"messageVideo",media:{...media,mime:"video/mp4"}},
    {...graph,mediaKind:"messageAnimation",media:{...media,mime:"image/gif"}}
  ]};
  const items=[album,{...post(11),body:text},rich,{...post(13),body:text},part(14)];
  await page.route("**/*",route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname;
    const send=options=>route.fulfill(options).catch(()=>{});
    if(["/","/reader.js","/reader.css","/access.js","/access.css","/favicon.svg","/icon-180.png"].includes(path))
      return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    if(path.startsWith("/media/")){
      requests.push(path.split("/").pop()+":"+(url.searchParams.get("block")??""));
      return send({path:"news_hub/web/favicon.svg",headers:{"Cache-Control":"no-store"}});
    }
    if(path==="/api/decision"&&req.postDataJSON().label!=="exposed")votes.push(req.postDataJSON().label);
    const json={
      "/session":{session:"mock"},
      "/api/auth":{state:"ready",connection:"Ready",sources:1},
      "/api/chats":{folders:{},counts:{},total:1,chats:[
        {id:"11",name:"Канал",channel:true,active:true},
        {id:"12",name:"Новый канал",channel:true,active:false}
      ]},
      "/api/open/11":{messages:[album],boundary:"0"},
      "/api/open/12":{messages:[{...post(20),source:"12"}],boundary:"0"},
      "/api/history/11":{messages:[]},
      "/api/history/12":{messages:[]},
      "/api/timeline":{items,sources:1,threshold:.5,queued:0,topicCounts:{tech:items.length}}
    }[path]||{sources:1};
    return send({json});
  });
  await page.goto("http://127.0.0.1:18902/#ticket=test");
  await page.locator("#news").click();
  const card=n=>page.locator(`#posts article[data-mid="${n}"]`);
  const ready=()=>card(1).locator(".album img").evaluateAll(
    imgs=>imgs.filter(img=>img.complete&&img.naturalWidth&&img.hasAttribute("src")).length);
  const go=async(n,edge="start")=>{
    await card(n).evaluate((node,block)=>node.scrollIntoView({block,behavior:"instant"}),edge);
    await page.waitForTimeout(260);
  };
  await card(1).locator(".album img").first().waitFor();
  await page.waitForTimeout(350);
  const first=await ready();
  assert.ok(requests.every(key=>Number(key.split(":")[0])<=10),"distant posts must stay idle");
  await go(1,"end");
  const bottom=await ready();
  await page.locator("#scroll").evaluate(el=>el.scrollTop+=el.clientHeight*2);
  await page.waitForTimeout(300);
  const nearby=await ready();
  await go(1);
  const back=await ready();
  console.log({width,first,bottom,nearby,back,requests:requests.length});
  assert.deepEqual([first,bottom,nearby,back],[10,10,10,10]);
  assert.equal(requests.length,10,"short reversals must not refetch photos");
  await go(1,"end");
  const like=card(1).locator(".up");
  await like.click();
  const notice=page.locator("#toast");
  await notice.waitFor();
  assert.equal(await notice.evaluate(n=>n.firstChild.textContent),"Оценка сохранена");
  await notice.getByRole("button",{name:"Отменить"}).click();
  await page.waitForFunction(()=>document.querySelector(".up").getAttribute("aria-pressed")==="false");
  assert.deepEqual(votes.filter(x=>x!=="seen"),["like","remove"]);

  // Keep scrolling past the settle timer. The whole rich post must start loading anyway.
  const during=await card(12).evaluate(async node=>{
    const sc=document.querySelector("#scroll");
    node.scrollIntoView({behavior:"instant"});
    const until=performance.now()+420;
    while(performance.now()<until){
      sc.scrollTop+=2;
      await new Promise(resolve=>requestAnimationFrame(resolve));
    }
    return [...node.querySelectorAll("img[src]")].map(el=>new URL(el.src).searchParams.get("block"));
  });
  assert.deepEqual(during,["0","2"]);
  await page.waitForTimeout(180);
  assert.equal(await ready(),0,"far-away albums must be released");
  assert.deepEqual(requests.slice(10).sort(),["12:0","12:2"],"keep video, GIF, spoilers and collapsed photos lazy");
  await card(12).locator("summary").click();
  await page.waitForSelector('details img[src]');
  assert.ok(requests.includes("12:4"));
  await card(12).getByRole("button",{name:"Показать вложение"}).click();
  await page.waitForSelector('img[src*="block=6"]');
  assert.ok(requests.includes("12:6"));
  assert.equal(requests.filter(k=>k==="12:0").length,1);
  assert.equal(await card(12).locator("img").first().evaluate(img=>img.naturalWidth>0),true);
  await page.locator("#tg").click();
  await page.locator('[data-cid="11"]').click();
  await card(1).waitFor();
  await page.waitForTimeout(350);
  assert.equal(await ready(),10);
  await card(1).locator(".votes button").first().click();
  await notice.waitFor();
  assert.equal(await notice.evaluate(n=>n.firstChild.textContent),"Оценка учтена");
  if(width===1180){
    await page.locator('[data-cid="12"]').click();
    await card(20).locator(".votes button").first().click();
    await notice.waitFor();
    assert.match(await notice.innerText(),/канал в разборе/);
  }
  assert.deepEqual(errors,[]);
  await page.close();
  console.log("OK",width,height);
}

(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{
    for(const [w,h] of [[1180,670],[820,1024],[390,844]])await check(browser,w,h);
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
