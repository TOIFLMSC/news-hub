// Local Chrome only. All API calls, including read receipts, stay inside the fixture.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const labels=["politics","military","economy","ai","tech","it","science","health","games","humor","society","other"];
const sample=[
 ["politics","Мировая повестка","Делегации договорились о встрече в пятницу. На повестке — новый порядок пересечения границы и открытие двух пунктов пропуска."],
 ["economy","Деловая среда","Биржа продлевает вечернюю сессию на час. Новый график вступит в силу в понедельник и затронет торги акциями и облигациями."],
 ["ai","Мастерская ИИ","Вышла открытая модель распознавания речи. Она работает без подключения к сети и различает нескольких собеседников."],
 ["tech","Инженерный журнал","Обновление браузера уменьшило расход памяти при работе с десятками открытых вкладок."],
 ["tech","Разработка","Новый движок выгружает неактивные страницы. Разработчики рассказали, как восстанавливается их состояние."],
];
async function test(browser,width){
  const mobile=width<940;
  const page=await browser.newPage({viewport:{width,height:850},hasTouch:mobile});
  page.setDefaultTimeout(4000);
  const errors=[],changes=[],votes=[];
  let delayRead=false,restored=false;
  page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/*", async route=>{
    const req=route.request(),url=new URL(req.url()),p=url.pathname;
    if(["/","/reader.js","/reader.css","/favicon.svg","/access.js","/access.css","/icon-180.png"].includes(p))
      return route.fulfill({path:"news_hub/web"+(p==="/"?"/index.html":p)});
    let json={sources:5};
    if(p==="/session")json={session:"mock"};
    if(p==="/api/auth")json={state:"ready",connection:"Ready",sources:5};
    if(p==="/api/chats")json={total:5,readRevision:1,counts:{},folders:{},chats:sample.map(([_,name],i)=>({id:String(i+1),name,channel:true,active:true,preview:""}))};
    if(p==="/api/unread"){await new Promise(r=>setTimeout(r,100));json={readRevision:1,changed:{}}}
    if(p==="/api/pilot/topic"){
      const data=req.postDataJSON(),item=data.items[0];
      changes.push(data);
      if(item.source==="3"&&item.revision===3)
        return route.fulfill({status:409,json:{detail:{reason:"edited",source:"3",mid:"21",revision:8,stamp:"fresh",preview:"Обновлённый текст"}}});
    }
    if(p==="/api/pilot/not-ad")restored=true;
    if(p==="/api/decision"){
      const vote=req.postDataJSON();
      votes.push(vote);
      if(delayRead&&vote.label==="seen"&&vote.source==="1"){
        await new Promise(r=>setTimeout(r,800));
        return route.fulfill({status:503,json:{}});
      }
    }
    if(p==="/api/timeline"){
      const order=url.searchParams.get("order").split(",");
      const filter=url.searchParams.get("category");
      const items=sample.map(([category,name,body],i)=>({
        category,name,body,source:String(i+1),mid:"21",revision:3,predicted:category,
        published:Math.floor(Date.now()/1000)-6000+i*360,score:.73,story:category,kind:"messageText"
      })).filter(m=>filter==="all"||m.category===filter).sort((a,b)=>order.indexOf(a.category)-order.indexOf(b.category));
      json={items,topicCounts:{politics:1,economy:1,ai:1,tech:2},threshold:.5,sources:5,queued:0};
      if(url.searchParams.get("mode")==="missed"){
        json.items=restored?[]:[{...items[0],ad:true}];
      }
    }
    return route.fulfill({json}).catch(()=>{});
  });
  const theme=({1024:"mist",761:"night",390:"day"})[width]||"glass";
  await page.addInitScript(({theme,labels,width})=>{
    localStorage.setItem("hub.theme",JSON.stringify(theme));
    if(width===375||width===1280){
      const old=labels.filter(k=>!["military","it"].includes(k));
      [old[4],old[3]]=[old[3],old[4]];
      localStorage.setItem("hub.topicOrder",JSON.stringify(old));
    }
  },{theme,labels,width});
  await page.goto("http://127.0.0.1:18902/#ticket=test");
  const click=selector=>page.locator(selector).first().click();
  await click("#news");
  const first=()=>page.locator(".topicSection").first().getAttribute("data-section");
  assert.equal(await first(),"politics");
  const order=await page.locator("#priorityList .priorityEditor .topicRow").evaluateAll(rows=>rows.map(r=>r.dataset.section));
  if(!mobile){
    assert.equal(order.length,12);
    assert.equal(order[order.indexOf("politics")+1],"military");
    assert.equal(order[order.indexOf("tech")+1],"it");
    if(width===1280)assert.ok(order.indexOf("science")<order.indexOf("tech"));
  }
  assert.equal(await page.locator("#feedBar select").count(),0);
  assert.equal(await page.locator("#orderTopics").isVisible(),mobile);
  assert.ok((await page.locator("#feedBar").boundingBox()).height<=50);
  await page.waitForTimeout(260);
  if(process.env.TOPIC_SHOTS)await page.screenshot({path:".local/topics"+width+".png"});
  assert(await page.evaluate(()=>document.body.scrollWidth<=innerWidth));
  if(mobile){
    await page.tap("#orderTopics");
    if(process.env.TOPIC_SHOTS)await page.screenshot({path:".local/order"+width+".png"});
    if(width===761||width===390){
      const cdp=await page.context().newCDPSession(page);
      const rect=await page.locator(".prioritySheet [data-section=economy] .grip").boundingBox();
      for(const dy of [0,-10,-20,-40,-64,-80,-95,-108]){
        await cdp.send("Input.dispatchTouchEvent",{type:dy===0?"touchStart":"touchMove",
          touchPoints:[{x:rect.x+16,y:rect.y+14+dy}]});
        await page.waitForTimeout(40);
      }
      await cdp.send("Input.dispatchTouchEvent",{type:"touchEnd",touchPoints:[]});
    }else for(let i=0;i<2;i++)await page.tap(".prioritySheet [data-section=economy] .raise");
    await page.tap(".prioritySheet+.primary");
  }else{
    const row=page.locator("#priorityList .priorityEditor .topicRow");
    assert.equal(await row.count(),labels.length);
    const a=await row.nth(2).boundingBox(),b=await row.nth(0).boundingBox();
    await page.mouse.move(a.x+82,a.y+20);await page.mouse.down();
    await page.mouse.move(b.x+85,b.y+3,{steps:12});await page.mouse.up();
  }
  await page.waitForSelector('.topicSection:first-child[data-section=economy]');
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.getItem("hub.topicOrder"))[0]),"economy");
  await click(".editTopic");
  if(process.env.TOPIC_SHOTS)await page.screenshot({path:".local/change"+width+".png"});
  for(const [key,label] of Object.entries({politics:"Политика",military:"Военное",it:"IT",tech:"Технологии",games:"Игры и кино",humor:"Юмор"}))
    assert.equal(await page.locator(".topicChooser [data-section="+key+"]").innerText(),label);
  await click(".topicChooser [data-section=science]");
  await page.waitForSelector('.topicSection[data-section=science]');
  assert.equal(changes[0].topicSchema,2);
  assert.deepEqual(changes[0].items,[{source:"2",mid:"21",revision:3,category:"science"}]);
  await click("#toast button");await page.waitForSelector('.topicSection[data-section=economy]');
  assert.equal(changes[1].items[0].category,null);
  await click(".story .editTopic");await click(".topicChooser [data-section=ai]");
  await page.waitForSelector('[data-section=ai] .story');
  assert.deepEqual(changes[2].items.map(r=>r.source),["4","5"]);
  assert.equal(await page.locator(".topicSection[data-section=tech]").count(),0);
  if(!mobile){
    await page.locator('#priorityList [data-section=politics] button').press("Alt+ArrowUp");
    await page.waitForSelector('.topicSection:first-child[data-section=politics]');
  }
  async function filterTopic(key){
    const rail=await page.locator("#topicRail").isVisible();
    if(!rail)await click("#orderTopics");
    await click((rail?"#priorityList":".prioritySheet")+' [data-section="'+key+'"] .topicJump');
  }
  await filterTopic("tech");
  await page.waitForSelector(".topicSection[data-section=tech] .story");
  await click(".story .editTopic");await click(".topicChooser [data-section=games]");
  await page.waitForSelector(".topicSection[hidden]",{state:"attached"});
  assert.equal(await page.locator(".topicSection:visible").count(),0);
  await click("#toast button");
  await page.waitForSelector(".topicSection[data-section=tech] .story");
  await click('[data-mode=review]');await page.waitForSelector(".feedHint");
  assert.equal(await page.locator(".editTopic,.topicHeading").count(),0);
  if(width===1280||width===375){
    await filterTopic("all");
    await click('[data-mode=all]');
    const firstPost='#posts article[data-source="1"]';
    const edited='#posts article[data-source="3"]';
    await click(edited+" .editTopic");
    await click(".topicChooser [data-section=economy]");
    await page.waitForSelector(".topicUpdate");
    assert.match(await page.locator(".topicUpdate").textContent(),/Обновлённый текст/);
    assert.equal(changes.at(-1).items[0].revision,3);
    await click(".topicUpdate button");
    await page.waitForSelector('[data-section=economy] '+edited.replace("#posts ",""));
    assert.deepEqual(changes.at(-1).items,[{source:"3",mid:"21",revision:8,stamp:"fresh",category:"economy"}]);
    await click(firstPost+" .down");
    await page.waitForSelector(firstPost+" .reason");
    if(process.env.TOPIC_SHOTS)await page.screenshot({path:".local/reasons"+width+".png"});
    await page.locator(firstPost).getByText("Реклама",{exact:true}).click();
    await page.waitForSelector(firstPost,{state:"detached"});
    await click("#toast button");
    await page.waitForSelector(firstPost);
    assert.deepEqual(votes.filter(v=>v.label!=="seen").map(v=>v.label),["dislike","ad","remove"]);
    await click('[data-mode=missed]');
    await page.waitForSelector(".notAd");
    if(process.env.TOPIC_SHOTS)await page.screenshot({path:".local/filtered"+width+".png"});
    await click(".notAd");
    await page.waitForSelector(".feedHint");
    assert.equal(await page.locator(".notAd").count(),0);
    assert(restored);
    if(width===1280){
      delayRead=true;
      votes.length=0;
      await click('[data-mode=all]');
      await page.waitForSelector(firstPost);
      const count=async k=>Number(await page.locator('#priorityList [data-section="'+k+'"] small').first().textContent({timeout:300}).catch(()=>"0"));
      assert.equal(await count("all"),5);
      await page.waitForFunction(()=>!document.querySelector('#priorityList [data-section=politics] small'),null,{timeout:1000});
      assert.equal(await count("politics"),0);
      assert.equal(await count("all"),5-votes.length);
      await page.waitForTimeout(950);
      assert.equal(await count("politics"),1);
      assert.equal(await count("all"),6-votes.length);
      assert(votes.every(v=>v.label==="seen"));
    }
  }
  assert.deepEqual(errors,[]);
  await page.close();
  console.log(width,"OK");
}
(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{for(const width of [1280,375,320,761,390,1024])await test(browser,width)}
  finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
