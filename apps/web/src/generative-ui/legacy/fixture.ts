// Legacy free-view 3D example used only by archived free-view replay tests.

export const FREE_VIEW_3D_EXAMPLE_HTML =
  "<div id='viewer' style='width:100%;height:320px'></div>" +
  "<p id='status'>正在读取构象数据…</p>" +
  "<script src='https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js'></script>" +
  "<script>var data=window.__SEXTANS_DATA__||{records:[]};var record=data.records[0];" +
  "var output=record&&record.data?record.data.output:null;" +
  "var item=output&&output.results?output.results[0]:null;var conformer=item&&item.conformer;" +
  "var statusNode=document.getElementById('status');" +
  "if(!conformer||!conformer.atoms||!conformer.atoms.length){" +
  "statusNode.textContent=(item&&item.conformer_error?item.conformer_error.message:'')" +
  "||'该分子暂无可用的权威构象数据';" +
  "}else{statusNode.textContent=item.molecular_formula+'：'+conformer.atoms.length" +
  "+' 个原子，'+conformer.bonds.length+' 个键（权威构象，种子 '+conformer.seed+'）';" +
  "if(typeof $3Dmol!=='undefined'){" +
  "var atoms=conformer.atoms.map(function(a){return {elem:a.element,x:a.x,y:a.y,z:a.z};});" +
  "var bonds=conformer.bonds.map(function(b){return {a:b.a,b:b.b,order:b.order};});" +
  "var viewer=$3Dmol.createViewer('viewer',{backgroundColor:'white'});" +
  "viewer.addModel(JSON.stringify({atoms:atoms,bonds:bonds}),'json');" +
  "viewer.setStyle({stick:{radius:0.14}});viewer.zoomTo();viewer.render();}}</script>";

export const FREE_VIEW_3D_EXAMPLE_PROGRAM =
  "root = Col([view])\n" +
  `view = HtmlView(${JSON.stringify(FREE_VIEW_3D_EXAMPLE_HTML)}, "query_record:call-3d", 420, "3D 分子视图")`;
