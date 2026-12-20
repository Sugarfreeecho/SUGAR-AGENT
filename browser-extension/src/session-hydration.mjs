import {applyTimeline} from './timeline.mjs';
import {eventKey} from './shared.mjs';
export function replaySessionBuffer(state,events,owner,current){
  if(!owner || owner!==current)return state;
  return events.reduce((next,event)=>{
    const key=event.replayed_snapshot && event.execution_id
      ? 'execution:'+owner+':'+event.execution_id+':'+event.execution_runtime_seq
      : eventKey(event,owner);
    return applyTimeline(next,event,key);
  },state);
}
