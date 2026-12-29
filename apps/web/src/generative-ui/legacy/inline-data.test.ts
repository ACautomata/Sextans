import { describe, expect, it } from "vitest";
import { detectInlineFreeViewData } from "./inline-data";

describe("free view inline task data detector", () => {
  it.each([
    ["coordinate triples", "<script>var c=[[1.234,2.345,3.456],[4.567,5.678,6.789]];</script>"],
    ["high precision triple", "<script>var a=[0.1234,0.5678,0.9012];</script>"],
    ["vector call", "<script>var v=new THREE.Vector3(0.1234, 0.5678, 0.9012);</script>"],
    ["xyz object", '<script>var a={"x":0.1234,"y":0.5678,"z":0.9012};</script>'],
    ["aromatic SMILES literal", '<script>var smiles = "c1ccccc1";</script>'],
    ["single quoted SMILES", "<script>var smiles = 'CC(=O)O';</script>"],
    ["SMILES attribute", '<div data-smiles="C1=CC=CC=C1"></div>'],
    ["SMILES visible text", "<p>CC(=O)O</p>"],
    ["simple atom chain", '<script>var s = "CCO";</script>'],
    ["numeric rows array", '<script>var rows = [["A", 1.5], ["B", 2.5], ["C", 3.5]];</script>'],
    ["object record array", "<script>var rows = [{name: 'A', value: 1.5}, {name: 'B', value: 2.5}];</script>"],
    ["flat decimal array", "<script>var ys=[1.2, 3.4, 5.6, 7.8];</script>"],
    ["visible scientific value", "<table><tr><td>-6.812</td></tr></table>"],
    ["fabricated atom literal array", '<script>var atoms=[["C",0,0,0],["O",1,0,0]];</script>'],
    ["fabricated Float32Array geometry", "<script>var p=new Float32Array([0,0,0,1.4,0,0.5,0,1,0]);</script>"],
    ["fabricated atom object", '<script>var a={elem:"C",x:0,y:0,z:0};</script>'],
    ["inline XYZ coordinate lines", '<script>var mol="C 0.1234 1.2345 -2.3456 O 1.4000 0.0000 0.0000";</script>'],
    [
      "geometry generated from injected SMILES",
      '<script>var s=window.__SEXTANS_DATA__.records[0].data.output.results[0].smiles;var v=$3Dmol.createViewer("viewer");v.addModel(s,"smi");</script>',
    ],
    [
      "browser cheminformatics from injected SMILES",
      '<script>var s=window.__SEXTANS_DATA__.records[0].data.output.results[0].smiles;var m=RDKit.MolFromSmiles(s);</script>',
    ],
  ])("flags %s", (_label, html) => {
    expect(detectInlineFreeViewData(html)).not.toBeNull();
  });

  it.each([
    [
      "data-reading render script",
      "<div id='out'>加载中</div><script>var d=window.__SEXTANS_DATA__;document.getElementById('out').textContent=d.records[0].data.output.items[0].name;</script>",
    ],
    [
      "layout css",
      "<style>body{margin:0;padding:8px;background:rgba(0,0,0,.5);font-family:sans-serif}</style><div class='card'>说明</div>",
    ],
    [
      "loop and palette script",
      "<script>var colors=['#fff','#000'];function draw(){var s=3;for(var i=0;i<s;i++){document.body.appendChild(document.createElement('div'));}}</script>",
    ],
    [
      "svg path geometry",
      "<svg viewBox='0 0 100.5 50.25'><path d='M 10.5 20.5 L 30.25 40.75'/></svg>",
    ],
    [
      "numeric layout options",
      "<script>var width=640,height=360;var opts={margin:12,padding:8};</script>",
    ],
    ["toolbar markup", "<div class='toolbar'><button type='button'>继续提问</button></div>"],
    [
      "3dmol script reading injected coordinates",
      '<div id="viewer"></div><script src="https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js"></script><script>var d=window.__SEXTANS_DATA__;var v=$3Dmol.createViewer("viewer");v.addModel(JSON.stringify(d.records[0].data.output.conformer),"json");v.setStyle({stick:{}});v.zoomTo();v.render();</script>',
    ],
    [
      "continue asking script",
      '<div id="status">等待</div><button id="ask" type="button">继续提问</button><script>document.getElementById("ask").addEventListener("click",function(){window.__SEXTANS_CONTINUE_ASKING__("请解释这个结果的差异")});</script>',
    ],
    [
      "3dmol conformer script reading injected coordinates",
      "<div id='viewer' style='width:100%;height:320px'></div><p id='status'>正在读取构象数据…</p>" +
        "<script src='https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js'></script>" +
        "<script>var data=window.__SEXTANS_DATA__||{records:[]};var record=data.records[0];" +
        "var output=record&&record.data?record.data.output:null;" +
        "var item=output&&output.results?output.results[0]:null;var conformer=item&&item.conformer;" +
        "var statusNode=document.getElementById('status');" +
        "if(!conformer||!conformer.atoms||!conformer.atoms.length){" +
        "statusNode.textContent=(item&&item.conformer_error?item.conformer_error.message:'')||'该分子暂无可用的权威构象数据';" +
        "}else{statusNode.textContent=item.molecular_formula+'：'+conformer.atoms.length+' 个原子，'+conformer.bonds.length+' 个键（权威构象，种子 '+conformer.seed+'）';" +
        "if(typeof $3Dmol!=='undefined'){" +
        "var atoms=conformer.atoms.map(function(a){return {elem:a.element,x:a.x,y:a.y,z:a.z};});" +
        "var bonds=conformer.bonds.map(function(b){return {a:b.a,b:b.b,order:b.order};});" +
        "var viewer=$3Dmol.createViewer('viewer',{backgroundColor:'white'});" +
        "viewer.addModel(JSON.stringify({atoms:atoms,bonds:bonds}),'json');" +
        "viewer.setStyle({stick:{radius:0.14}});viewer.zoomTo();viewer.render();}}</script>",
    ],
    [
      "three.js conformer script reading injected coordinates",
      "<div id='scene'></div><script type='module'>" +
        "import * as THREE from 'https://unpkg.com/three@0.160.0/build/three.module.js';" +
        "var data=window.__SEXTANS_DATA__;var conformer=data.records[0].data.output.results[0].conformer;" +
        "var scene=new THREE.Scene();var atomGeometry=new THREE.SphereGeometry(0.25,16,12);" +
        "var material=new THREE.MeshStandardMaterial({color:0x8899aa});" +
        "var camera=new THREE.PerspectiveCamera(45,1,0.1,100);camera.position.set(0,0,12);" +
        "conformer.atoms.forEach(function(atom){var mesh=new THREE.Mesh(atomGeometry,material);" +
        "mesh.position.set(atom.x,atom.y,atom.z);scene.add(mesh);});</script>",
    ],
  ])("allows %s", (_label, html) => {
    expect(detectInlineFreeViewData(html)).toBeNull();
  });

  it("classifies fabricated geometry and smiles-derived geometry", () => {
    expect(
      detectInlineFreeViewData('<script>var atoms=[["C",0,0,0],["O",1,0,0]];</script>')?.kind,
    ).toBe("atom_literal");
    expect(
      detectInlineFreeViewData("<script>var p=new Float32Array([0,0,0,1.4,0,0.5,0,1,0]);</script>")
        ?.kind,
    ).toBe("atom_literal");
    expect(
      detectInlineFreeViewData(
        '<script>var s=window.__SEXTANS_DATA__.records[0].data.output.results[0].smiles;var v=$3Dmol.createViewer("viewer");v.addModel(s,"smi");</script>',
      )?.kind,
    ).toBe("smiles_geometry");
    expect(
      detectInlineFreeViewData(
        '<script>var s=window.__SEXTANS_DATA__.records[0].data.output.results[0].smiles;var m=RDKit.MolFromSmiles(s);</script>',
      )?.kind,
    ).toBe("smiles_geometry");
  });
});
