import {readFile} from 'node:fs/promises';
import {fileURLToPath} from 'node:url';

export const mainFollowPath=fileURLToPath(new URL('../../frontend/src/app/modules/smooth-stream.js',import.meta.url));
export const followModuleId='virtual:sugaragent-smooth-follow';
const exportedSymbols=['createSmoothFollowController','computeSmoothFollowSpringStep','computeSmoothRevealCount','takeSmoothTextPrefix','SMOOTH_STREAM_CONFIG'];
// The main UI concatenates this source into its runtime. Export only its
// dependency-free primitives for the extension; validate the boundary and
// every exported symbol at build time.
export async function mainFollowModuleSource(){
  const source=await readFile(mainFollowPath,'utf8');
  const match=/^[ \t]*(?:const|let|var)\s+smoothFollowController\s*=\s*createSmoothFollowController\(\s*\)\s*;/m.exec(source);
  if(!match)throw new Error('Main UI smooth-follow source boundary changed');
  const body=source.slice(0,match.index);
  for(const symbol of exportedSymbols){
    if(!new RegExp(`\\b(?:function|const|let|var)\\s+${symbol}\\b`).test(body)){
      throw new Error(`Main UI smooth-follow missing required export: ${symbol}`);
    }
  }
  return `const window={__MYAGENT_FEATURES__:{smoothStream:true},matchMedia:query=>globalThis.matchMedia?.(query) || {matches:false}};\n${body}\nexport {${exportedSymbols.join(',')}};`;
}
export function mainSmoothFollowPlugin(){
  const resolved='\0'+followModuleId;
  return {name:'sugaragent-main-smooth-follow',resolveId:id=>id===followModuleId ? resolved : undefined,
    async load(id){if(id!==resolved)return;this.addWatchFile(mainFollowPath);return mainFollowModuleSource();}};
}
