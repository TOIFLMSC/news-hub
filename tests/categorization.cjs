// Local Chrome fixture. Every request, including authentication, is intercepted.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");

const reasons=[
  "scan","waiting","rule_limit","owner","baseline_changed","stale","unsupported",
  "no_coverage","duplicate","length","incomplete","regression","boundary","no_gain",
  "improved","unconfirmed","refusal","paused","rate_check","budget","improvement_budget",
  "cooldown","revoked","cancelled","offline"
];
const phase={spent:0,reserved:0,calls:0};
const snapshot={
  state:"waiting",reason:"scan",activeVersion:"v2",rules:["Правило"],decisions:3,
  totalDecisions:17,errors:[],rollbackVersion:"v1",rollbackAllowed:false,
  budget:{limit:4,analysis:phase,evaluation:phase},
  history:reasons.map(reason=>({
    reason,state:"rejected",created:1765001000,before:"economy",after:"politics",
    baseline:"v1",examples:3,spent:0.02,reserved:0.07,elapsed:0,calls:1
  }))
};

async function test(browser){
  const page=await browser.newPage({viewport:{width:320,height:568},isMobile:true,hasTouch:true});
  page.setDefaultTimeout(4000);
  await page.route("**/*",route=>{
    const path=new URL(route.request().url()).pathname;
    if(["/","/reader.js","/reader.css","/access.js","/access.css","/favicon.svg"].includes(path))
      return route.fulfill({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    const responses={
      "/session":{session:"mock"},
      "/api/auth":{state:"ready",connection:"Ready",sources:0},
      "/api/chats":{folders:{},chats:[],total:0},
      "/api/settings/categorization":snapshot
    };
    return route.fulfill({json:responses[path]||{}});
  });
  await page.goto("https://fixture.invalid/#ticket=test");
  await page.tap("#appearance");
  await page.tap("#openCategorization");
  const box=page.locator(".categorization");
  const status=box.locator(":scope > p").first();
  assert.match(await status.innerText(),/каналам.*исправлений/);
  assert.equal(await box.locator(".rollback").count(),0);
  const metric=(host,label)=>host.locator(".statRow").filter({hasText:label}).locator("b").innerText();
  assert.equal(await metric(box,"Решений за 30 дней"),"17");
  assert.equal(await metric(box,"Активных проверенных решений"),"3");
  const messages=await box.locator("details > summary + p").allTextContents();
  assert.equal(messages.length,reasons.length);
  for(const [index,reason] of reasons.entries()){
    assert.match(messages[index],/[А-ЯЁ]/,reason);
    assert.doesNotMatch(messages[index],/Причина неизвестна/,reason);
  }
  assert.match(messages[reasons.indexOf("no_coverage")],/контрольном наборе/);
  assert.match(messages[reasons.indexOf("boundary")],/контрпримере/);
  const trial=box.locator("details").nth(1);
  await trial.locator("summary").tap();
  assert.match(await metric(trial,"Расход"),/^0,02/);
  assert.match(await metric(trial,"В резерве"),/^0,07/);
  snapshot.reason="duplicate";
  snapshot.rollbackAllowed=true;
  await box.locator(".budgetReload").tap();
  assert.equal(await status.innerText(),"Такое правило уже есть.");
  assert.equal(await box.locator(".rollback").count(),1);
  snapshot.state="checking";
  delete snapshot.rollbackAllowed;
  await box.locator(".budgetReload").tap();
  assert.equal(await status.innerText(),"Такой запрос уже зарегистрирован.");
  assert.equal(await box.locator(".rollback").count(),0);
  snapshot.reason="future_code";
  await box.locator(".budgetReload").tap();
  assert.equal(await status.innerText(),"Причина неизвестна.");
  await page.close();
}

(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{await test(browser)}finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
