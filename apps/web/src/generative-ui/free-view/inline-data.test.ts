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
  ])("allows %s", (_label, html) => {
    expect(detectInlineFreeViewData(html)).toBeNull();
  });
});
