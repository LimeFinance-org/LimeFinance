// Public field subset captured from unipcs /swaps on 2026-09-06.
// No authorization, cookies or account wallet addresses are included.
export const memeBuy={
  id:'4f869f24-0e07-4f34-b994-3f4ee6d3a40a',createdAt:'2026-09-05T23:34:23.124Z',
  inTradeId:null,outTradeId:'91d31755-23e1-4e93-9272-ce4408fc4d2c',inNetworkId:1399811149,outNetworkId:4663,
  inTokenAddress:'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',outTokenAddress:'0x385f4f8ae47651ce5f58f5265395a669f8281e18',
  inHumanAmount:31845.23,outHumanAmount:745098.65,humanUsdAmountIn:31857.22,humanUsdAmountOut:31505.74
};
export const newestMemeBuy={...memeBuy,id:'81aea30b-d5ee-457a-8ea1-8ae5985393f3',createdAt:'2026-09-05T23:41:28.806Z',inHumanAmount:9029.99,outHumanAmount:177173.07,humanUsdAmountIn:9029.1,humanUsdAmountOut:8527.69};
export const ethSale={
  id:'44386755-ecc3-4c93-9389-1ce08b55fd82',createdAt:'2026-09-05T23:40:43.402Z',inTradeId:'9ddc1190-b358-4b61-9be4-ba8e91af3a25',outTradeId:null,
  inNetworkId:4663,outNetworkId:1399811149,inTokenAddress:'0x0bd7d308f8e1639fab988df18a8011f41eacad73',outTokenAddress:memeBuy.inTokenAddress,
  inHumanAmount:3.64957,outHumanAmount:9041.23,humanUsdAmountIn:9057.03,humanUsdAmountOut:9035.86
};
export const smallEthSale={...ethSale,id:'17332a38-093d-481a-83b2-d57d8fdf8d40',createdAt:'2026-09-05T23:33:45.435Z',inTradeId:'1c90bfc8-bf19-405e-8ffd-cff0d31cd6f6',inHumanAmount:0.54744,outHumanAmount:1356.97,humanUsdAmountIn:1358.54,humanUsdAmountOut:1356.13};
export function legacyMemeSignal(){
  return {id:'unipcs:'+memeBuy.id,swapId:memeBuy.id,profile:'unipcs',action:'SWAP',symbol:'未知代币',address:null,network:'4663',chain:'Robinhood',tradeId:null,
    inAddress:memeBuy.inTokenAddress,outAddress:memeBuy.outTokenAddress,inNetwork:memeBuy.inNetworkId,outNetwork:memeBuy.outNetworkId,inQuantity:memeBuy.inHumanAmount,outQuantity:memeBuy.outHumanAmount,
    value:null,quantity:null,ratio:null,price:null,createdAt:memeBuy.createdAt,detectedAt:Date.parse('2026-09-05T23:34:25Z'),telegram:'未启用'};
}
