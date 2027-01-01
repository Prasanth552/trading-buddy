// Run with node tests/test_nifty_dashboard.js. No broker or browser required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const page = fs.readFileSync(__dirname+'/../src/dashboard/channel_app.py','utf8');
const script = page.split('<script>')[1].split('</script>')[0];
new vm.Script(script);
const elements = {};
const $ = id => elements[id] ??= {
  classList:{toggle(){}}, setAttribute(){}, replaceChildren(){}, querySelectorAll(){return []}
};
const ctx = vm.createContext({
  $, CH:'nifty', VIEW:'trades', snapshots:new Map(), AT:[], CF:'all', shown:20, LTP:{},
  document:{createElement:()=>({}),querySelectorAll:()=>[]},
  rRing(){},rC(){}
});
function section(start, end){
  const a=script.indexOf(start), b=script.indexOf(end,a);
  assert(a>=0 && b>a);
  return script.slice(a,b);
}
vm.runInContext(section('function inr(', 'async function cp(')+
  section('function rHero(', 'function rRing(')+section('function rChips(', 'function rC(')+
  section('function rO(', 'let niftyMode=')+section('function niftySnapshot(', 'function switchCh(')+
  section('function paint(', 'new ResizeObserver('),ctx);
const leg={symbol:'NIFTY 25000 CE',expiry:'2026-12-29',qty:65,entry:'09:22',
  buy:100,mark:120,stop:24900,net:1240,gross:1300,status:'OPEN'};
const today='2026-12-24';
ctx.niftyData={today,days:[
  {day:today,asof:'10:00',pct:0.4,filtered:true,nifty_all:[leg],nifty035:[],
   nifty_floor_1k:[{...leg,floor:1000,status:'FLOOR',exit:'09:35:10',net:980,gross:1040}],
   nifty_floor_2k:[{...leg,qty:130}],nifty_floor_4k_8lot:[{...leg,qty:520,floor:8000,net:8100,gross:8300}]},
  {day:'2026-12-23',pct:0.4,nifty_all:[{...leg,status:'SL',exit:'10:00',net:-30,gross:30}]}
]};
ctx.chooseNifty('nifty_all');
assert.equal(ctx.snapshots.get('nifty').stats.total_pnl,-30);
assert.equal(ctx.snapshots.get('nifty').stats.today_pnl,1240);
assert.match($('ow').innerHTML,/120.00/);
assert.doesNotMatch($('ow').innerHTML,/Close Position/);
assert.match($('hw').innerHTML,/SL Hit/);
$('niftyFilter').checked=true;
ctx.chooseNifty('nifty_all');
assert.match($('niftySummary').textContent,/Skipped/);
assert.equal(ctx.AT.length,0);
ctx.chooseNifty('nifty_floor_1k');
const stats=ctx.snapshots.get('nifty').stats;
assert.equal(stats.win_rate,100);
assert.equal(stats.pnl_curve[0],980);
assert.equal(stats.total_charges,60);
assert.match($('hw').innerHTML,/Profit Floor/);
assert.match($('hw').innerHTML,/₹980/);
assert.doesNotMatch($('hw').innerHTML,/₹920/);
ctx.chooseNifty('nifty_floor_2k');
assert.match($('ow').innerHTML,/Inactive/);
assert.equal($('hc').textContent,0);
ctx.chooseNifty('nifty_floor_4k_8lot');
assert.match($('niftyRule').textContent,/₹4,000 steps/);
assert.match($('ow').innerHTML,/520/);
assert.match($('ow').innerHTML,/₹8,000/);
assert.equal(ctx.snapshots.get('nifty').stats.today_pnl,8100);
ctx.chooseNifty('nifty_floor_2k');
assert.equal(ctx.AT[0].qty,130);
assert.match($('channelName').textContent,/2 lots/);
assert.match($('ow').innerHTML,/130/);
ctx.rO([{...leg,id:1,price:100}]);
assert.match($('ow').innerHTML,/Close Position/);
assert.match(page,/id=nifty_floor_2k_sl85 onclick="chooseNifty\('nifty_floor_2k_sl85'\)"/);
ctx.chooseNifty('nifty_floor_2k_sl85');
assert.equal(ctx.AT.length,0);
assert.match($('niftyNotice').textContent,/No paper data/);
ctx.niftyData.days[0].nifty_floor_2k_sl85=[
  {...leg,qty:130,range85:true,stop:24915,status:'RANGE_SL',exit:'09:45:05',exit_index:24914.5,net:-3500,gross:-3430},
  {...leg,qty:130,range85:true,stop:24985,floor:2000,symbol:'NIFTY 24900 PE',entry:'10:00'}
];
ctx.chooseNifty('nifty_floor_2k_sl85');
assert.match($('channelName').textContent,/2 lots · ₹2,000 Floor · 85% SL/);
assert.match($('niftyRule').textContent,/5s closes/);
assert.match($('ow').innerHTML,/85% Index SL.*24985/);
assert.match($('ow').innerHTML,/₹2,000/);
assert.match($('hw').innerHTML,/85% Range SL.*24914.5/);
assert.equal(ctx.snapshots.get('nifty').stats.total_pnl,-3500);
ctx.chooseNifty('nifty_floor_2k');
assert.equal(ctx.snapshots.get('nifty').stats.total_pnl,0);
assert.doesNotMatch($('niftyRule').textContent,/85%/);
