"use strict";
const $ = id => document.getElementById(id);
const make = (tag, text, cls) => {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  return el;
};
let file, result, index = 0, tab = "raw", zoom = 1, folded = false, selected;
const hidden = new Set();
const regions = new Map(), entries = new Map();
const palette = ["#087c67","#295fc0","#9340a7","#b8530d","#bf3650","#50626d","#785a00","#007486"];
const page = () => result?.pages[index];
const current = () => ({
  raw: result?.raw_json[index],
  blocks: page()?.child_boxes?.length
    ? { layout_boxes: page()?.boxes, child_tables: result?.architecture_mapping_preview[index]?.hierarchy || page()?.child_boxes }
    : page()?.boxes,
  gaps: result?.architecture_mapping_preview[index],
})[tab];
const json = obj => JSON.stringify(obj, null, 2);
const lower = text => text.toLocaleLowerCase();

function choose(files) {
  if ($("file").disabled) return;
  file = files.length === 1 ? files[0] : null;
  let message = files.length > 1 ? "Select only one document." : "";
  if (file && (!/\.(pdf|jpe?g|png)$/i.test(file.name) || file.size > 5242880 || !file.size)) {
    message = "Choose a non-empty PDF, JPG or PNG up to 5 MiB.";
    file = null;
  }
  $("filename").textContent = file ? file.name : "Drop a payslip here or browse files";
  $("status").textContent = message;
  $("file").value = "";
  $("analyze").disabled = !file;
  $("clear").hidden = !file;
  result = null;
  tab = "raw";
  $("timing").textContent = "";
  $("diagnostics").hidden = true;
  $("diagnostics").querySelector("pre").textContent = "";
  showPage(0);
}
$("file").onchange = e => choose(e.target.files);
$("clear").onclick = () => choose([]);
for (const event of ["dragover","dragleave","drop"]) {
  $("drop").addEventListener(event, e => {
    e.preventDefault();
    $("drop").classList.toggle("drag", event === "dragover");
    if (event === "drop") choose(e.dataTransfer.files);
  });
}
$("analyze").onclick = async () => {
  const body = new FormData();
  body.append("file", file);
  $("file").disabled = $("analyze").disabled = $("clear").disabled = true;
  const start = Date.now();
  const update = () => $("analyze").textContent = "Analyzing… " + Math.floor((Date.now()-start)/1000) + " s";
  update();
  const timer = setInterval(update, 1000);
  $("status").textContent = "Running local layout detection and recognition. The first page may take longer.";
  try {
    const response = await fetch("/api/v1/dev/payslip/paddleocr-vl-inspect", {method:"POST",body});
    const data = await response.json();
    if (!response.ok) throw Error(data.detail || "Analysis failed.");
    result = data;
    $("timing").textContent = data.pages.length + " page(s) · " + (data.diagnostics.total_ms/1000).toFixed(1) + " s total";
    $("diagnostics").hidden = false;
    $("diagnostics").querySelector("pre").textContent = json(data.diagnostics);
    $("status").textContent = data.diagnostics.warnings.join(" ");
    showPage(0);
  } catch (error) {
    $("status").textContent = error.message;
  } finally {
    clearInterval(timer);
    $("analyze").textContent = "Analyze with PaddleOCR-VL-1.6";
    $("file").disabled = $("analyze").disabled = $("clear").disabled = false;
  }
};

function highlight(id, origin, pin = false) {
  if (pin) selected = id;
  for (const map of [regions,entries]) {
    for (const [key, el] of map) el.classList.toggle("hot", key === id);
  }
  if (!id) return;
  if (origin === "box") {
    const entry = entries.get(id);
    if (!entry) return;
    for (let el = entry.parentElement; el && el !== $("tree"); el = el.parentElement) {
      if (el.tagName === "DETAILS") el.open = true;
    }
    if (pin) entry.open = true;
    const top = entry.getBoundingClientRect().top - $("tree").getBoundingClientRect().top;
    if (top < 0 || top > $("tree").clientHeight - 40 || pin) $("tree").scrollTop += top - 15;
  } else if (pin) {
    const box = regions.get(id);
    if (box && box.style.display !== "none") box.scrollIntoView({block:"nearest", inline:"nearest"});
  }
}

function link(el, id, origin) {
  el.onmouseenter = () => highlight(id, origin);
  el.onmouseleave = () => highlight(selected);
  el.onclick = () => {
    if (origin === "box" && !entries.has(id)) setTab("blocks");
    highlight(id, origin, true);
  };
}

function svg(tag, attrs, text) {
  const el = document.createElementNS("http://www.w3.org/2000/svg",tag);
  for (const [key,value] of Object.entries(attrs)) el.setAttribute(key,value);
  if (text) el.textContent = text;
  return el;
}

function draw() {
  const p = page();
  const overlay = $("overlay");
  overlay.replaceChildren();
  regions.clear();
  if (!p) return;
  overlay.setAttribute("viewBox", [0,0,p.width,p.height].join(" "));
  const allBoxes = [...p.boxes, ...(p.child_boxes || [])];
  const labels = [...new Set(result.pages.flatMap(item => [...item.boxes, ...(item.child_boxes || [])].map(b => b.label)))];
  const color = label => palette[labels.indexOf(label) % palette.length];
  for (const label of new Set(allBoxes.map(b => b.label))) {
    const button = make("button", label + " · " + allBoxes.filter(b => b.label === label).length);
    button.style.setProperty("--color",color(label));
    button.setAttribute("aria-pressed","true");
    button.onclick = () => {
      if (hidden.has(label)) hidden.delete(label); else hidden.add(label);
      button.setAttribute("aria-pressed",String(!hidden.has(label)));
      for (const b of allBoxes.filter(b => b.label === label))
        regions.get(b.id).style.display = hidden.has(label) ? "none" : "";
    };
    $("legend").append(button);
  }
  // Draw smaller boxes and dashed child tables last so parents never intercept events.
  const area = ({bbox:[x,y,r,b]}) => (r-x)*(b-y);
  for (const b of [...allBoxes].sort((a,b) => area(b)-area(a))) {
    const [x,y,r,d] = b.bbox, ink = color(b.label);
    const title = (b.is_child ? "↳ " : "") + (b.order == null ? "" : b.order + " · ") + b.label;
    const g = svg("g",{tabindex:0,role:"button","aria-label":title});
    const badge = svg("g",{class:"badge"});
    badge.append(svg("rect",{fill:ink,width:8+title.length*7,height:17,rx:2}),
                 svg("text",{x:4,y:12},title));
    const rectAttrs = {class:"region",x,y,width:Math.max(1,r-x),height:Math.max(1,d-y),fill:ink,stroke:ink};
    if (b.is_child) rectAttrs["stroke-dasharray"] = "5 3";
    g.append(svg("title",{},title),svg("rect",rectAttrs),badge);
    regions.set(b.id,g);
    link(g,b.id,"box");
    g.onkeydown = e => { if (["Enter"," "].includes(e.key)) {e.preventDefault();g.onclick();} };
    overlay.append(g);
  }
  sizeBadges();
}

function sizeBadges() {
  if (!page() || !$("sheet").clientWidth) return;
  const unit = page().width / $("sheet").clientWidth;
  for (const b of [...page().boxes, ...(page().child_boxes || [])]) {
    const [x,y] = b.bbox;
    const badge = regions.get(b.id)?.querySelector(".badge");
    if (badge) badge.setAttribute("transform","translate("+x+" "+Math.max(0,y-17*unit)+") scale("+unit+")");
  }
}
new ResizeObserver(sizeBadges).observe($("sheet"));

function setZoom(value) {
  zoom = Math.min(4, Math.max(.5,value));
  $("sheet").style.width = zoom*100+"%";
  $("fit").textContent = Math.round(zoom*100)+"%";
  $("minus").disabled = !result || zoom <= .5;
  $("plus").disabled = !result || zoom >= 4;
  $("fit").disabled = !result;
}
$("minus").onclick = () => setZoom(zoom-.25);
$("plus").onclick = () => setZoom(zoom+.25);
$("fit").onclick = () => setZoom(1);
$("prev").onclick = () => showPage(index-1);
$("next").onclick = () => showPage(index+1);

function showPage(i) {
  selected = null;
  hidden.clear();
  index = i;
  const p = page();
  $("prev").disabled = !i;
  $("next").disabled = !p || i+1 === result.pages.length;
  $("page").textContent = p ? (i+1)+" / "+result.pages.length : "0 / 0";
  $("legend").textContent = p ? (p.boxes.length ? "" : "No regions detected") : "Detected categories will appear here";
  $("placeholder").hidden = !!p;
  $("sheet").hidden = !p;
  if (p) $("image").src = p.image; else $("image").removeAttribute("src");
  $("dimensions").textContent = p ? p.width+" × "+p.height+" px · "+p.boxes.length+" regions · "+(p.inference_ms/1000).toFixed(1)+" s" : "Select a region to inspect its JSON.";
  $("canvas").scrollTo(0,0);
  setZoom(1);
  draw();
  setTab(tab);
}

function treeNode(key, value, parent, query, depth = 0) {
  const multi = value !== null && typeof value === "object";
  const hit = !query || lower(key).includes(query);
  const caption = make("span",key === "" ? "" : key+": ","key");
  if (!multi) {
    if (!hit && !lower(json(value)).includes(query)) return null;
    const row = make("div",undefined,"row");
    row.append(caption,make("span",json(value),"value"));
    return row;
  }
  const el = make("details");
  const head = make("summary");
  const list = Array.isArray(value);
  head.append(caption, list ? "["+value.length+"]" : "{ "+Object.keys(value).length+" }");
  el.append(head);
  const box = (tab === "blocks" && depth === 1 && Array.isArray(current())) ? value :
    (tab === "blocks" && parent === "layout_boxes") ? value :
    ((tab === "blocks" || tab === "gaps") && value && typeof value.id === "string" && value.semantic_type) ? {id:"p"+(index+1)+"-"+value.id} :
    tab === "raw" && ["parsing_res_list","boxes"].includes(parent) ?
      page().boxes.find(b => b.raw_list === parent && b.raw_index === Number(key)) : null;
  for (const [name,child] of Object.entries(value)) {
    const node = treeNode(name,child,key,hit ? "" : query,depth+1);
    if (node) el.append(node);
  }
  if (!hit && el.childElementCount === 1) return null;
  el.open = depth === 0 || !!query || (!folded && (depth < 3 || !!box));
  if (box) {
    el.className = "node";
    entries.set(box.id,el);
    link(el,box.id,"json");
  }
  return el;
}

function renderTree() {
  entries.clear();
  const tree = $("tree");
  tree.replaceChildren();
  tree.scrollTop = 0;
  if (!result) {
    const empty = make("div",undefined,"empty");
    empty.append(make("b","Waiting for analysis"),"Page output will appear here.");
    tree.append(empty);
    return;
  }
  tree.append(treeNode("",current(),"",lower($("search").value.trim())) || make("div","No matching keys or values.","empty"));
  if (selected) highlight(selected);
}
function setTab(name) {
  tab = name;
  folded = false;
  $("fold").textContent = "Collapse";
  $("search").value = "";
  for (const button of document.querySelectorAll("[data-tab]")) {
    button.classList.toggle("active",button.dataset.tab === tab);
    button.setAttribute("aria-pressed",String(button.dataset.tab === tab));
  }
  for (const id of ["copy","search","fold"]) $(id).disabled = !result;
  $("info").textContent = {raw:"Raw PaddleOCR-VL-1.6 output · Current page",blocks:"Pixel coordinates · Scores refer to layout detection",gaps:"Deterministic page preview only · No onboarding changes"}[tab];
  $("summary").hidden = !result || name !== "gaps";
  $("summary").textContent = "";
  if (!$("summary").hidden) {
    const gap = current();
    $("summary").className = gap && !gap.reviewRequired ? "pass" : "";
    $("summary").textContent = !gap ? "Comparison unavailable" :
      (gap.reviewRequired ? "Review required · "+gap.reviewReasons.join(", ") : "Page checks passed") + " · ±₹1 tolerance";
  }
  renderTree();
}
for (const b of document.querySelectorAll("[data-tab]")) b.onclick = () => setTab(b.dataset.tab);
$("search").oninput = renderTree;
$("fold").onclick = () => {
  folded = !folded;
  $("fold").textContent = folded ? "Expand" : "Collapse";
  for (const el of $("tree").querySelectorAll("details")) el.open = !folded || el.parentElement === $("tree");
};
$("copy").onclick = async () => {
  try {
    await navigator.clipboard.writeText(json(current()));
    $("copy").textContent = "Copied";
  } catch { $("copy").textContent = "Copy failed"; }
  setTimeout(() => $("copy").textContent = "Copy JSON",1500);
};
choose([]);
