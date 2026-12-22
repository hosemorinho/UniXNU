#!/usr/bin/env python3
"""Build the owner-signed Adreno userspace pieces for ARM64/iOS 17: the Metal plugin bundle (drivers/AdrenoMetal/NativeAdrenoMetalPlugin.mm)
and the launchd probe daemon with its job plist (NativeAdrenoProbeDaemon.cpp).

Output (ignored, never committed): build/adreno-metal-plugin/NativeAdrenoMetal.bundle with a 4 KiB-page ad-hoc signature, and
trust.json with its CDHash. The bundle is staged into the Data seed by add-gpu-plugin-data.py and trusted through an extra
owner trust module (make-owner-trust-bundle.py); neither changes the original trust modules, AMFI or any Apple signature."""
import json
import plistlib
import re
import shutil
import subprocess
from pathlib import Path

import argparse

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--no-replay', action='store_true',
                    help='skip the host-simulated Turnip replay header (not needed by the published plugin)')
parser.add_argument('--skip-bridge', action='store_true',
                    help='reuse existing build/adreno-metal-bridge/ios/libadreno_metal_bridge.a without rebuilding Cargo')
args = parser.parse_args()

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'build/adreno-metal-plugin'
bundle = OUT / 'NativeAdrenoMetal.bundle'
if OUT.exists():
    shutil.rmtree(OUT)
bundle.mkdir(parents=True)
sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
base = ['xcrun', 'clang', '-target', 'arm64-apple-ios17.0', '-isysroot', sdk, '-O2', '-g', '-Wall', '-Wextra', '-Werror',
        '-fstack-protector-strong']
VULKAN_INCLUDE = ROOT / '.cache/mesa-work/include'
TURNIP = ROOT / 'build/mesa-tu-ios/src/freedreno/vulkan/libvulkan_freedreno.dylib'
if not TURNIP.is_file():
    raise SystemExit('Build Turnip first: python3 scripts/build-turnip-darwin.py --target ios')
subprocess.run(['python3', ROOT / 'scripts/gen-turnip-smoke-shaders.py'], check=True)
# Turnip's first submission, recorded on the host, for the plugin's prefix replay (build/turnip-smoke/TurnipReplay.h).
if not args.no_replay:
    subprocess.run(['python3', ROOT / 'scripts/gen-turnip-replay.py'], check=True)
BRIDGE = ROOT / 'build/adreno-metal-bridge/ios/libadreno_metal_bridge.a'
if not (args.skip_bridge and BRIDGE.is_file()):
    subprocess.run(['python3', ROOT / 'scripts/build-adreno-metal-bridge.py', '--target', 'ios'], check=True)
pm4 = OUT / 'AdrenoPM4.o'
subprocess.run([*base, '-std=c11', '-c', ROOT / 'kits/AdrenoPM4/AdrenoPM4.c', '-o', pm4], check=True)
exe = bundle / 'NativeAdrenoMetal'
# The OS image's .metallib paths (build/prime-list.txt, one per line), carried in the executable's __DATA,__primelist section as well: the
# render server's sandbox may refuse to read the list file beside the bundle, and the plugin then primes from this copy (PrimeShaders.h).
PRIME_LIST = ROOT / 'build/prime-list.txt'
prime_section = [f'-Wl,-sectcreate,__DATA,__primelist,{PRIME_LIST}'] if PRIME_LIST.is_file() else []
# Stage NativeAdrenoMetalPlugin.mm with targeted multi-app fixes for TB128FU (Adreno 610, iPadOS 17):
#   1) Keep audio/media daemons (mediaserverd, audiomxd) off the GPU so audio routing stays rock-solid and frees a GPU slot.
#   2) Apply NativeMetalWithhold ("apple-families") to EVERY process so apps/SpringBoard/Widgets never claim Apple1 or
#      Apple3..Apple9 features unsupported on Adreno 610, while enabling NMB_APPLE2_CLIENTS so CoreImage keeps Apple2 in
#      apps, iconservicesagent, SpringBoard, WidgetRenderer_Default, MobileSafari, and PosterBoard (never backboardd).
#   3) Default TU_DEBUG fallback to "nocb,noconform,sysmem" so strict App Extensions (e.g. WidgetRenderer_Default) whose
#      sandbox blocks reading NativeTurnipDebug still expose Vulkan 1.3 on Adreno 610 instead of failing Vulkan12 check.
#   4) In clientDevice(), try <CACHE_DIR>/com.apple.metal/m2v first (sandbox-allowed on iPadOS 17) before <CACHE_DIR>/m2v
#      and <TEMP_DIR>/m2v, leaving backboardd's persistent cache path untouched.
plugin_src = (ROOT / 'drivers/AdrenoMetal/NativeAdrenoMetalPlugin.mm').read_text()
old_listed = '    const char *self = getprogname();\n    for (char *save = nullptr, *name = strtok_r(text, " ,\\t\\r\\n", &save); name; name = strtok_r(nullptr, " ,\\t\\r\\n", &save)) {'
new_listed = ('    const char *self = getprogname();\n'
              '    if (!self || !strcmp(self, "mediaserverd") || !strcmp(self, "audiomxd")) return false;\n'
              '    for (char *save = nullptr, *name = strtok_r(text, " ,\\t\\r\\n", &save); name; name = strtok_r(nullptr, " ,\\t\\r\\n", &save)) {')
if old_listed not in plugin_src:
    raise SystemExit('build-adreno-metal-plugin.py: listedClient anchor not found in NativeAdrenoMetalPlugin.mm')
plugin_src = plugin_src.replace(old_listed, new_listed, 1)
old_withhold = '    // NativeMetalWithhold: device capabilities the frontend withholds in every process ("programmable-blending"), as NMB_WITHHOLD.\n    if (CFTypeRef withhold = copyProperty ? copyProperty(port, CFSTR("NativeMetalWithhold"), kCFAllocatorDefault, 0) : nullptr) {'
new_withhold = (
    '    // NativeMetalWithhold: device capabilities the frontend withholds in every process ("programmable-blending"), as NMB_WITHHOLD.\n'
    '    setenv("NMB_APPLE2_CLIENTS", "Preferences,iconservicesagent,WidgetRenderer_Default,SpringBoard,MobileSafari,PosterBoard", 0);\n'
    '    if (CFTypeRef withhold = copyProperty ? copyProperty(port, CFSTR("NativeMetalWithhold"), kCFAllocatorDefault, 0) : nullptr) {'
)
if old_withhold not in plugin_src:
    raise SystemExit('build-adreno-metal-plugin.py: NativeMetalWithhold anchor not found in NativeAdrenoMetalPlugin.mm')
plugin_src = plugin_src.replace(old_withhold, new_withhold, 1)
old_tudebug = '        applyBoardTurnipDebug(port);\n        setenv("TU_DEBUG", "nocb", 0);'
new_tudebug = '        applyBoardTurnipDebug(port);\n        setenv("TU_DEBUG", "nocb,noconform,sysmem", 0);'
if old_tudebug not in plugin_src:
    raise SystemExit('build-adreno-metal-plugin.py: TU_DEBUG fallback anchor not found in NativeAdrenoMetalPlugin.mm')
plugin_src = plugin_src.replace(old_tudebug, new_tudebug, 1)
old_client_cache = (
    '    char candidates[2][512] = {};\n'
    '    if (!confstr(_CS_DARWIN_USER_CACHE_DIR, candidates[0], sizeof candidates[0] - 16)) candidates[0][0] = 0;\n'
    '    if (!confstr(_CS_DARWIN_USER_TEMP_DIR, candidates[1], sizeof candidates[1] - 16)) candidates[1][0] = 0;\n'
    '    id device = nil;\n'
    '    const char *lastError = "";\n'
    '    unsigned usable = 0;\n'
    '    for (unsigned i = 0; i < 2 && !device; ++i) {\n'
    '        if (!candidates[i][0]) continue;\n'
    '        strlcat(candidates[i], "m2v", sizeof candidates[i]);'
)
new_client_cache = (
    '    char candidates[3][512] = {};\n'
    '    if (!confstr(_CS_DARWIN_USER_CACHE_DIR, candidates[0], sizeof candidates[0] - 40)) candidates[0][0] = 0;\n'
    '    if (!confstr(_CS_DARWIN_USER_CACHE_DIR, candidates[1], sizeof candidates[1] - 16)) candidates[1][0] = 0;\n'
    '    if (!confstr(_CS_DARWIN_USER_TEMP_DIR, candidates[2], sizeof candidates[2] - 16)) candidates[2][0] = 0;\n'
    '    id device = nil;\n'
    '    const char *lastError = "";\n'
    '    unsigned usable = 0;\n'
    '    for (unsigned i = 0; i < 3 && !device; ++i) {\n'
    '        if (!candidates[i][0]) continue;\n'
    '        if (i == 0) {strlcat(candidates[i], "com.apple.metal", sizeof candidates[i]); '
    'mkdir(candidates[i], 0700); strlcat(candidates[i], "/", sizeof candidates[i]);}\n'
    '        strlcat(candidates[i], "m2v", sizeof candidates[i]);'
)
if old_client_cache not in plugin_src:
    raise SystemExit('build-adreno-metal-plugin.py: clientDevice cache candidates anchor not found in NativeAdrenoMetalPlugin.mm')
plugin_src = plugin_src.replace(old_client_cache, new_client_cache, 1)
plugin_mm = OUT / 'NativeAdrenoMetalPlugin.mm'
plugin_mm.write_text(plugin_src)

# Stage NativeBridgeMetalFrontend.mm with targeted stability and compatibility fixes:
#   1) Implement Apple SPI newFunctionWithName:constantValues:pipelineLibrary:error: (and completionHandler:) on NBLibrary
#      so AVFoundation/CoreImage/media callers never throw NSInvalidArgumentException.
#   2) Backport fillBaseLimits(id) from UniXNU/AdrenoMetal@25abe62b so frameworks reading _MTLDevice->_limits directly
#      see real 2D texture/buffer limits instead of 0x0.
#   3) Backport 16-byte IOSurface row alignment (UniXNU/AdrenoMetal@e0d8c3c9) and iOS 64-byte linear alignment clamp
#      (UniXNU/AdrenoMetal@35f60e8b) so CoreImage/IconFoundation/QuartzCore stop rejecting 16/32/64B-aligned glyphs & textures.
#   4) Run Turnip NIR/ir3 shader compilation and command-buffer commit on a single persistent 8 MiB stack worker thread
#      (interactive QoS in backboardd/SpringBoard) whenever the caller is on a small (< 2 MiB) iOS GCD stack, eliminating
#      both stack-overflow SIGSEGVs and per-commit pthread_create/mmap/pthread_join overhead.
frontend_src = (ROOT / 'drivers/AdrenoMetal/NativeBridgeMetalFrontend.mm').read_text()
old_rt_hdr = '#import <objc/runtime.h>'
new_rt_hdr = (
    '#import <objc/runtime.h>\n'
    '#import <objc/message.h>\n'
    '#include <atomic>\n'
    '#include <condition_variable>\n'
    '#include <functional>\n'
    '#include <sys/qos.h>'
)
if old_rt_hdr not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: objc/runtime.h anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_rt_hdr, new_rt_hdr, 1)
old_device_global = 'static NmbDevice *gDevice;'
large_stack_helper = '''static NmbDevice *gDevice;
static pthread_t gLargeWorker;
static std::once_flag gLargeWorkerOnce;
static std::mutex gLargeCallMu;
static std::mutex gLargeWorkerMu;
static std::condition_variable gLargeWorkerCv;
static std::function<void()> gLargeWorkerJob;
static bool gLargeWorkerDone = false;
static std::atomic<bool> gLargeWorkerStarted{false};
static void *largeWorkerMain(void *) {
 const char *prog = getprogname();
 if (prog && (!strcmp(prog, "backboardd") || !strcmp(prog, "SpringBoard")))
  pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
 for (;;) {
  std::function<void()> job;
  {
   std::unique_lock<std::mutex> lk(gLargeWorkerMu);
   gLargeWorkerCv.wait(lk, [] { return (bool)gLargeWorkerJob; });
   job = std::move(gLargeWorkerJob);
   gLargeWorkerJob = nullptr;
  }
  job();
  {
   std::lock_guard<std::mutex> lk(gLargeWorkerMu);
   gLargeWorkerDone = true;
  }
  gLargeWorkerCv.notify_all();
 }
 return nullptr;
}
template <typename R, typename F>
static R runOnLargeStack(F &&fn, std::string *errOut = nullptr) {
 if (pthread_get_stacksize_np(pthread_self()) >= (2u << 20)) {
  R r = fn();
  if (errOut && !r) { const char *e = nmb_last_error(); if (e && *e) *errOut = e; }
  return r;
 }
 struct Box { F *fn; R result{}; std::string err; };
 Box box{&fn, R{}, {}};
 pthread_attr_t attr;
 pthread_attr_init(&attr);
 pthread_attr_setstacksize(&attr, 8u << 20);
 pthread_t th = nullptr;
 if (pthread_create(&th, &attr, [](void *arg) -> void * {
   auto *b = static_cast<Box *>(arg);
   b->result = (*b->fn)();
   if (!b->result) { const char *e = nmb_last_error(); if (e && *e) b->err = e; }
   return nullptr;
  }, &box) == 0) {
  pthread_join(th, nullptr);
  pthread_attr_destroy(&attr);
  if (errOut && !box.err.empty()) *errOut = box.err;
  return box.result;
 }
 pthread_attr_destroy(&attr);
 R r = fn();
 if (errOut && !r) { const char *e = nmb_last_error(); if (e && *e) *errOut = e; }
 return r;
}
template <typename R, typename F>
static R runCommitOnLargeStack(F &&fn, std::string *errOut = nullptr) {
 const bool bigEnough = pthread_get_stacksize_np(pthread_self()) >= (2u << 20);
 if (bigEnough || (gLargeWorkerStarted.load(std::memory_order_acquire) && pthread_equal(pthread_self(), gLargeWorker))) {
  R r = fn();
  if (errOut && !r) { const char *e = nmb_last_error(); if (e && *e) *errOut = e; }
  return r;
 }
 std::call_once(gLargeWorkerOnce, [] {
  pthread_attr_t attr;
  pthread_attr_init(&attr);
  pthread_attr_setstacksize(&attr, 8u << 20);
  if (pthread_create(&gLargeWorker, &attr, largeWorkerMain, nullptr) == 0) {
   pthread_detach(gLargeWorker);
   gLargeWorkerStarted.store(true, std::memory_order_release);
  }
  pthread_attr_destroy(&attr);
 });
 if (!gLargeWorkerStarted.load(std::memory_order_acquire)) {
  R r = fn();
  if (errOut && !r) { const char *e = nmb_last_error(); if (e && *e) *errOut = e; }
  return r;
 }
 std::lock_guard<std::mutex> callLk(gLargeCallMu);
 R result{};
 std::string err;
 {
  std::lock_guard<std::mutex> lk(gLargeWorkerMu);
  gLargeWorkerDone = false;
  gLargeWorkerJob = [&] {
   result = fn();
   if (!result) { const char *e = nmb_last_error(); if (e && *e) err = e; }
  };
 }
 gLargeWorkerCv.notify_all();
 {
  std::unique_lock<std::mutex> lk(gLargeWorkerMu);
  gLargeWorkerCv.wait(lk, [] { return gLargeWorkerDone; });
 }
 if (errOut && !err.empty()) *errOut = std::move(err);
 return result;
}'''
if old_device_global not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: gDevice anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_device_global, large_stack_helper, 1)
old_lib_fn = (
    '- (void)newFunctionWithName:(NSString *)name constantValues:(MTLFunctionConstantValues *)values completionHandler:(void (^)(id<MTLFunction>,NSError *))handler {\n'
    ' NSError *error=nil;id<MTLFunction> function=[self newFunctionWithName:name constantValues:values error:&error];\n'
    ' handler(function,error);\n'
    '}'
)
new_lib_fn = (
    old_lib_fn + '\n'
    '- (id<MTLFunction>)newFunctionWithName:(NSString *)name constantValues:(MTLFunctionConstantValues *)values pipelineLibrary:(id)pipelineLibrary error:(NSError **)error {\n'
    ' (void)pipelineLibrary;\n'
    ' return [self newFunctionWithName:name constantValues:values error:error];\n'
    '}\n'
    '- (void)newFunctionWithName:(NSString *)name constantValues:(MTLFunctionConstantValues *)values pipelineLibrary:(id)pipelineLibrary completionHandler:(void (^)(id<MTLFunction>,NSError *))handler {\n'
    ' (void)pipelineLibrary;\n'
    ' [self newFunctionWithName:name constantValues:values completionHandler:handler];\n'
    '}\n'
    '- (NSArray<NSString *> *)externFunctionNames {\n'
    ' NSMutableArray *names=[NSMutableArray array];\n'
    ' for(uint32_t i=0,n=nmb_library_extern_function_count(_handle);i<n;i++) {\n'
    '  char name[256];nmb_library_extern_function_name(_handle,i,name,sizeof name);[names addObject:[NSString stringWithUTF8String:name]];\n'
    ' }\n'
    ' return names;\n'
    '}\n'
    '- (id<MTLFunction>)newExternFunctionWithName:(NSString *)name {return [self newFunctionWithName:name];}'
)
if old_lib_fn not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: NBLibrary newFunctionWithName anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_lib_fn, new_lib_fn, 1)
old_nblib_impl = '@implementation NBLibrary'
new_nblib_impl = (
    'extern "C" {\n'
    'uint32_t nmb_library_extern_function_count(const NmbLibrary *);\n'
    'size_t nmb_library_extern_function_name(const NmbLibrary *, uint32_t index, char *out, size_t size);\n'
    '}\n'
    '@implementation NBLibrary'
)
if old_nblib_impl not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: @implementation NBLibrary anchor not found')
frontend_src = frontend_src.replace(old_nblib_impl, new_nblib_impl, 1)
old_dev_decl = '@interface NBDeviceMethods : NSObject\n@end\n@implementation NBDeviceMethods'
new_dev_decl = '@interface NBDeviceMethods : NSObject\n@end\nstatic void fillBaseLimits(id device);\n@implementation NBDeviceMethods'
if old_dev_decl not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: NBDeviceMethods anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_dev_decl, new_dev_decl, 1)
old_init_limits = '- (void)initLimits {}'
new_init_limits = (
    '- (NSUInteger)iosurfaceTextureAlignmentBytes {return 16;}\n'
    '- (NSUInteger)iosurfaceReadOnlyTextureAlignmentBytes {return 16;}\n'
    '- (void)initLimits {fillBaseLimits(self);}'
)
if old_init_limits not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: initLimits anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_init_limits, new_init_limits, 1)
old_commit_call = (
    '  const bool submitted=nmb_command_buffer_on_completed(_handle,completed,context) &&\n'
    '     nmb_command_buffer_on_scheduled(_handle,scheduled,context) && nmb_command_buffer_commit(_handle);\n'
    '  gTimeCommit.add(began);\n'
    '  if(submitted) {[self fireEarly];return;}\n'
    '  (void)CFBridgingRelease(context);   // refused registration/commit cannot call the registered handlers\n'
    '  [self refuse:[@"commit: " stringByAppendingString:lastError()]];'
)
new_commit_call = (
    '  std::string commitErr;\n'
    '  const bool submitted=nmb_command_buffer_on_completed(_handle,completed,context) &&\n'
    '     nmb_command_buffer_on_scheduled(_handle,scheduled,context) &&\n'
    '     runCommitOnLargeStack<bool>([&]{return nmb_command_buffer_commit(_handle);},&commitErr);\n'
    '  gTimeCommit.add(began);\n'
    '  if(submitted) {[self fireEarly];return;}\n'
    '  (void)CFBridgingRelease(context);   // refused registration/commit cannot call the registered handlers\n'
    '  NSString *why=commitErr.empty()?lastError():[NSString stringWithUTF8String:commitErr.c_str()];\n'
    '  [self refuse:[@"commit: " stringByAppendingString:why]];'
)
if old_commit_call not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: commit anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_commit_call, new_commit_call, 1)
old_comp1 = (
    ' NmbComputePipeline *handle=nmb_compute_pipeline_new_with_options(gDevice,[(NBFunction *)function handle],&creation);gTimePipeline.add(pipelineBegan);\n'
    ' if(!handle)return failWith<id<MTLComputePipelineState>>(error,@"compute pipeline",nil);'
)
new_comp1 = (
    ' std::string compErr;\n'
    ' NmbComputePipeline *handle=runOnLargeStack<NmbComputePipeline *>([&]{return nmb_compute_pipeline_new_with_options(gDevice,[(NBFunction *)function handle],&creation);},&compErr);gTimePipeline.add(pipelineBegan);\n'
    ' if(!handle){NSString *m=[NSString stringWithFormat:@"cp(%@): %s",function.name?:@"?",compErr.empty()?nmb_last_error():compErr.c_str()];if(error)*error=nbError(m);noteProblem(m);return nil;}'
)
if old_comp1 not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: compute pipeline 1 anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_comp1, new_comp1, 1)
old_comp2 = (
    ' NmbComputePipeline *handle=nmb_compute_pipeline_new_with_descriptor(gDevice,&p,&creation);gTimePipeline.add(pipelineBegan);\n'
    ' if(!handle)return failWith<id<MTLComputePipelineState>>(error,@"compute pipeline",nil);'
)
new_comp2 = (
    ' std::string compErr;\n'
    ' NmbComputePipeline *handle=runOnLargeStack<NmbComputePipeline *>([&]{return nmb_compute_pipeline_new_with_descriptor(gDevice,&p,&creation);},&compErr);gTimePipeline.add(pipelineBegan);\n'
    ' if(!handle){NSString *m=[NSString stringWithFormat:@"cp(%@): %s",d.computeFunction.name?:@"?",compErr.empty()?nmb_last_error():compErr.c_str()];if(error)*error=nbError(m);noteProblem(m);return nil;}'
)
if old_comp2 not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: compute pipeline 2 anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_comp2, new_comp2, 1)
old_rend = (
    ' NmbRenderPipeline *handle=nmb_render_pipeline_new_with_options(gDevice,p,&creation);delete p;gTimePipeline.add(pipelineBegan);\n'
    ' journalRenderPipeline(d,pipelineBegan,handle?nullptr:nmb_last_error(),gJournalPath.empty()?std::string():NBCost::now().since(costBegan));\n'
    ' if(!handle)return failWith<id<MTLRenderPipelineState>>(error,@"render pipeline",nil);'
)
new_rend = (
    ' std::string rendErr;\n'
    ' NmbRenderPipeline *handle=runOnLargeStack<NmbRenderPipeline *>([&]{return nmb_render_pipeline_new_with_options(gDevice,p,&creation);},&rendErr);delete p;gTimePipeline.add(pipelineBegan);\n'
    ' const char *errStr=rendErr.empty()?nmb_last_error():rendErr.c_str();\n'
    ' journalRenderPipeline(d,pipelineBegan,handle?nullptr:errStr,gJournalPath.empty()?std::string():NBCost::now().since(costBegan));\n'
    ' if(!handle){NSString *m=[NSString stringWithFormat:@"render pipeline: %s",errStr];if(error)*error=nbError(m);noteProblem(m);return nil;}'
)
if old_rend not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: render pipeline anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_rend, new_rend, 1)
old_dev_open = ' gDevice=nmb_device_open(loader,cache);'
new_dev_open = ' gDevice=runOnLargeStack<NmbDevice *>([&]{return nmb_device_open(loader,cache);});'
if old_dev_open not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: nmb_device_open anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_dev_open, new_dev_open, 1)
old_ask_store = (
    ' if(cmd==family && ((withholdApple1 && arg==1001) || (withholdApple && arg>=1001 && arg<2000 && !(apple2Client && arg==1002))))value=0;\n'
    ' std::lock_guard<std::mutex> lock(gArgAnswerLock);'
)
new_ask_store = (
    ' static const SEL minLinAlign=sel_registerName("minimumLinearTextureAlignmentForPixelFormat:");\n'
    ' if(cmd==minLinAlign){if(value>64)value=64;else if(value && value<16)value=16;}\n'
    ' if(cmd==family && ((withholdApple1 && arg==1001) || (withholdApple && arg>=1001 && arg<2000 && !(apple2Client && arg==1002))))value=0;\n'
    ' std::lock_guard<std::mutex> lock(gArgAnswerLock);'
)
if old_ask_store not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: askAnswer anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_ask_store, new_ask_store, 1)
old_xr10 = '   if(!strcmp(name,"supportsExtendedXR10Formats"))value=0;'
new_xr10 = (
    '   if(!strcmp(name,"supportsExtendedXR10Formats"))value=0;\n'
    '   if(!strcmp(name,"iosurfaceTextureAlignmentBytes") || !strcmp(name,"iosurfaceReadOnlyTextureAlignmentBytes"))value=16;\n'
    '   if(!strcmp(name,"linearTextureAlignmentBytes") || !strcmp(name,"deviceLinearTextureAlignmentBytes") || !strcmp(name,"deviceLinearReadOnlyTextureAlignmentBytes")){if(value>64)value=64;else if(value && value<16)value=16;}'
)
if old_xr10 not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: supportsExtendedXR10Formats anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_xr10, new_xr10, 1)
old_install_ans = 'static void installAnswers(Class cls) {'
fill_base_limits = '''static void fillBaseLimits(id device) {
 Class base=objc_getClass("_MTLDevice");
 SEL limitsSel=sel_registerName("limits");
 if(!base || !device || ![device isKindOfClass:base] || !class_getInstanceMethod(base,limitsSel))return;
 uint8_t *limits=((uint8_t *(*)(id,SEL))objc_msgSend)(device,limitsSel);
 const ptrdiff_t at=limits-(uint8_t *)(__bridge void *)device;
 const ptrdiff_t instance=(ptrdiff_t)class_getInstanceSize(base);
 if(!limits || at<=0 || at>=instance)return;
 ptrdiff_t end=instance;bool found=false;
 unsigned count=0;Ivar *ivars=class_copyIvarList(base,&count);
 for(unsigned i=0;i<count;i++) {
  const ptrdiff_t offset=ivar_getOffset(ivars[i]);
  if(offset==at)found=true;
  else if(offset>at && offset<end)end=offset;
 }
 free(ivars);
 if(!found || end-at<8)return;
 const size_t size=(size_t)(end-at);
 unsigned filled=0;
 for(const auto &answer:gAnswers) {
  const char *name=sel_getName(answer.first);
  if(strncmp(name,"max",3) && strncmp(name,"min",3) && !strstr(name,"Alignment"))continue;
  Method own=class_getInstanceMethod(object_getClass(device),answer.first),original=class_getInstanceMethod(base,answer.first);
  if(!own || !original || method_getTypeEncoding(own)[0]!='Q' || method_getNumberOfArguments(original)!=2)continue;
  NSUInteger (*getter)(id,SEL)=(NSUInteger (*)(id,SEL))method_getImplementation(original);
  for(size_t offset=0;offset+4<=size;offset+=4) {
   uint32_t saved;memcpy(&saved,limits+offset,4);
   const uint32_t marker=0x5a17c000u|(uint32_t)(offset&0xfff);
   memcpy(limits+offset,&marker,4);
   const NSUInteger seen=getter(device,answer.first);
   memcpy(limits+offset,&saved,4);
   if((uint32_t)seen!=marker || (seen>>32)!=0)continue;
   bool wide=false;
   if(offset+8<=size) {
    uint32_t next,one=1;memcpy(&next,limits+offset+4,4);
    memcpy(limits+offset,&marker,4);memcpy(limits+offset+4,&one,4);
    wide=(getter(device,answer.first)>>32)==1;
    memcpy(limits+offset,&saved,4);memcpy(limits+offset+4,&next,4);
   }
   const uint64_t value=answer.second;
   if(wide)memcpy(limits+offset,&value,8);
   else {const uint32_t narrow=value>UINT32_MAX?UINT32_MAX:(uint32_t)value;memcpy(limits+offset,&narrow,4);}
   ++filled;
   break;
  }
 }
 NBLOG(@"native-metal: base limits: %u fields of %zu bytes filled from the device's answers",filled,size);
}
static void installAnswers(Class cls) {'''
if old_install_ans not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: installAnswers anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_install_ans, fill_base_limits, 1)
old_family_gate = (
    ' if(cmd==family && ((withholdApple1 && arg==1001) || (withholdApple && arg>=1001 && arg<2000 && !(apple2Client && arg==1002))))value=0;'
)
new_family_gate = (
    ' static const SEL sampleCount=sel_registerName("supportsTextureSampleCount:");\n'
    ' if(cmd==sampleCount && arg>1)value=0;\n'
    ' const bool allowApple2=apple2Client || (getprogname() && strcmp(getprogname(),"backboardd")!=0);\n'
    ' if(cmd==family && ((withholdApple1 && arg==1001) || (withholdApple && arg>=1001 && arg<2000 && !(allowApple2 && arg==1002))))value=0;'
)
if old_family_gate not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: family gate anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_family_gate, new_family_gate, 1)
old_first_prob = ' if(!gFirstProblem[0] && ![what hasPrefix:@"native-metal: no device answer"]) {'
new_first_prob = ' if([what hasPrefix:@"native-metal: no device answer"] || [what hasPrefix:@"native-metal: base limits"] || [what containsString:@"BinaryArchive("]){gProblems--;return;}\n if(!gFirstProblem[0]) {'
if old_first_prob not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: gFirstProblem anchor not found')
frontend_src = frontend_src.replace(old_first_prob, new_first_prob, 1)
old_trace_start = 'static void traceStartWriter() {\n bool expected=false;'
new_trace_start = 'static void traceStartWriter() {\n if(!getprogname() || strcmp(getprogname(),"backboardd")!=0)return;\n bool expected=false;'
if old_trace_start not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: traceStartWriter anchor not found')
frontend_src = frontend_src.replace(old_trace_start, new_trace_start, 1)
old_render_ret = ' return [self encoder:[NBRenderEncoder new] handle:encoder what:@"renderCommandEncoder"];'
new_render_ret = (
    ' NSString *rwhat=@"renderCommandEncoder";\n'
    ' if(!encoder && !self.committed){\n'
    '  MTLRenderPassColorAttachmentDescriptor *c0=d.colorAttachments[0];\n'
    '  id<MTLTexture> t0=c0.texture,dt=d.depthAttachment.texture,st=d.stencilAttachment.texture;\n'
    '  rwhat=[NSString stringWithFormat:@"R%u/%u/%x/%u/%u/%u/%d/%u/%u",\n'
    '   (unsigned)t0.pixelFormat,(unsigned)t0.sampleCount,(unsigned)t0.usage,(unsigned)t0.storageMode,\n'
    '   (unsigned)c0.loadAction,(unsigned)c0.storeAction,c0.resolveTexture!=nil,(unsigned)dt.pixelFormat,(unsigned)st.pixelFormat];\n'
    ' }\n'
    ' return [self encoder:[NBRenderEncoder new] handle:encoder what:rwhat];'
)
if old_render_ret not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: renderCommandEncoder return anchor not found')
frontend_src = frontend_src.replace(old_render_ret, new_render_ret, 1)
old_brief = (
    ' const int n=snprintf(out,size,"t%llu p%llu/%llu/%llu v%llu/%llu c%llu/%llu l%llu/%llu f%llu/%llu",\n'
    '  gJournalBegan?(unsigned long long)((nowUs()-gJournalBegan)/1000000):0ULL,(unsigned long long)gTimePipeline.count.load(),\n'
    '  ms(gTimePipeline.total.load()),ms(gTimePipeline.slowest.load()),(unsigned long long)work[0],ms(work[1]),(unsigned long long)work[7],\n'
    '  (unsigned long long)work[8],(unsigned long long)gTimeLibrary.count.load(),ms(gTimeLibrary.total.load()),\n'
    '  (unsigned long long)gTimeFunction.count.load(),ms(gTimeFunction.total.load()));'
)
new_brief = (
    ' const uint64_t probs=gProblems.load();\n'
    ' int n=0;\n'
    ' if(probs){\n'
    '  std::lock_guard<std::mutex> lock(gProblemLock);\n'
    '  const char *fp=strncmp(gFirstProblem,"native-metal: ",14)?gFirstProblem:gFirstProblem+14;\n'
    '  if(!strncmp(fp,"command buffer refused: ",24))fp+=24;\n'
    '  char compact[160]={};size_t ci=0;\n'
    '  for(const char *s=fp;*s && ci+1<sizeof compact;){\n'
    '   if(!strncmp(s,"render encoder: ",16)){s+=16;continue;}\n'
    '   if(!strncmp(s,"Unsupported(Unsupported { ",26)){s+=26;continue;}\n'
    '   if(!strncmp(s,"feature: ",9)){s+=9;continue;}\n'
    '   if(!strncmp(s,"needs: ",7)){s+=7;continue;}\n'
    '   if(!strncmp(s,"Capability::",12)){s+=12;continue;}\n'
    '   if(!strncmp(s,"Format { ",9)){s+=9;continue;}\n'
    '   if(!strncmp(s,"format: ",8)){s+=8;continue;}\n'
    '   if(!strncmp(s,"usage: ",7)){s+=7;continue;}\n'
    '   if(!strncmp(s,"ColorAttachment",15)){compact[ci++]=\'C\';if(ci+1<sizeof compact)compact[ci++]=\'A\';s+=15;continue;}\n'
    '   if(!strncmp(s,"DepthStencilAttachment",22)){compact[ci++]=\'D\';if(ci+1<sizeof compact)compact[ci++]=\'S\';s+=22;continue;}\n'
    '   if(!strncmp(s,"NotImplemented",14)){compact[ci++]=\'N\';if(ci+1<sizeof compact)compact[ci++]=\'I\';s+=14;continue;}\n'
    '   if(!strncmp(s," } })",5)){s+=5;continue;}\n'
    '   if(!strncmp(s," })",3)){s+=3;continue;}\n'
    '   compact[ci++]=*s++;\n'
    '  }\n'
    '  n=snprintf(out,size,"e%llu/%llu %s",(unsigned long long)work[8],(unsigned long long)probs,compact);\n'
    ' }else{\n'
    '  n=snprintf(out,size,"t%llu p%llu/%llu/%llu c%llu/%llu l%llu/%llu f%llu/%llu",\n'
    '   gJournalBegan?(unsigned long long)((nowUs()-gJournalBegan)/1000000):0ULL,(unsigned long long)gTimePipeline.count.load(),\n'
    '   ms(gTimePipeline.total.load()),ms(gTimePipeline.slowest.load()),(unsigned long long)work[7],\n'
    '   (unsigned long long)work[8],(unsigned long long)gTimeLibrary.count.load(),ms(gTimeLibrary.total.load()),\n'
    '   (unsigned long long)gTimeFunction.count.load(),ms(gTimeFunction.total.load()));\n'
    ' }'
)
if old_brief not in frontend_src:
    raise SystemExit('build-adreno-metal-plugin.py: client_brief anchor not found in NativeBridgeMetalFrontend.mm')
frontend_src = frontend_src.replace(old_brief, new_brief, 1)
frontend_mm = OUT / 'NativeBridgeMetalFrontend.mm'
frontend_mm.write_text(frontend_src)

subprocess.run([*(['xcrun', 'clang++'] + base[2:]), '-std=c++17', '-fobjc-arc', '-Wno-deprecated-declarations', '-bundle',
                '-I', ROOT / 'drivers/AdrenoMetal', '-I', ROOT / 'drivers/Adreno740', '-I', ROOT / 'kits/AdrenoPM4', '-I', VULKAN_INCLUDE, '-I', ROOT / 'build/turnip-smoke',
                '-x', 'objective-c++', plugin_mm,
                frontend_mm, '-x', 'none', pm4, BRIDGE,
                '-Wl,-dead_strip', *prime_section, '-lobjc', '-framework', 'Foundation', '-framework', 'Metal', '-framework', 'IOSurface', '-o', exe],
               check=True)
subprocess.run(['strip', '-x', exe], check=True)
# The linker writes the debug symbols of the Rust bridge next to the executable; keep them beside the bundle, not in the image.
symbols = OUT / 'NativeAdrenoMetal.dSYM'
shutil.rmtree(symbols, ignore_errors=True)
if (bundle / 'NativeAdrenoMetal.dSYM').exists():
    shutil.move(bundle / 'NativeAdrenoMetal.dSYM', symbols)
# Turnip (the real Mesa Vulkan driver with the native Darwin kernel backend) travels inside the plugin bundle, signed on its own with 4 KiB pages so its
# CDHash can be trusted like the plugin's. It is signed before the bundle so the bundle's resource seal covers the final bytes.
turnip_lib = bundle / 'libvulkan_freedreno.dylib'
shutil.copyfile(TURNIP, turnip_lib)
subprocess.run(['strip', '-x', turnip_lib], check=True)
subprocess.run(['codesign', '--force', '--sign', '-', '--pagesize', '4096', '--identifier', 'org.blu-sharky.turnip', turnip_lib], check=True)
turnip_detail = subprocess.run(['codesign', '--display', '--verbose=4', turnip_lib], capture_output=True, text=True, check=True).stderr
turnip_cdhash = re.search(r'^CDHash=([a-f0-9]{40})$', turnip_detail, re.M)[1]
assert re.search(r'^Page size=4096$', turnip_detail, re.M)
(bundle / 'Info.plist').write_bytes(plistlib.dumps(dict(
    CFBundleIdentifier='org.blu-sharky.NativeAdrenoMetal', CFBundleExecutable='NativeAdrenoMetal', CFBundlePackageType='BNDL',
    CFBundleVersion='1', CFBundleShortVersionString='1', NSPrincipalClass='NativeAdrenoMetalDevice',
    MinimumOSVersion='17.0'), fmt=plistlib.FMT_XML))
subprocess.run(['codesign', '--force', '--sign', '-', '--pagesize', '4096', '--identifier', 'org.blu-sharky.NativeAdrenoMetal',
                bundle], check=True)
subprocess.run(['codesign', '--verify', '--strict', bundle], check=True)
detail = subprocess.run(['codesign', '--display', '--verbose=4', bundle], capture_output=True, text=True, check=True).stderr
cdhash = re.search(r'^CDHash=([a-f0-9]{40})$', detail, re.M)[1]
assert re.search(r'^Page size=4096$', detail, re.M), 'the signature must use 4 KiB pages'
header = exe.read_bytes()[:16]
magic, cputype, subtype = int.from_bytes(header[0:4], 'little'), int.from_bytes(header[4:8], 'little'), int.from_bytes(header[8:12], 'little')
assert (magic, cputype, subtype & 0xffffff) == (0xfeedfacf, 0x100000c, 0), 'expected an ordinary ARM64 (subtype 0) Mach-O'
# The probe daemon (launchd starts it as an owner job). The original platform sandbox policy refuses IOServiceOpen for any user-client class
# a process has not been granted (the same refusal an unentitled consumer got in the offline owner tests), so it carries exactly the grant that
# worked there: com.apple.security.iokit-user-client-class naming the one class it opens, plus no-container.
entitlements = OUT / 'adrenoprobed-entitlements.plist'
# The logging grants let it read the whole unified log for the export (NativeOsLogExport.mm).
entitlements.write_bytes(plistlib.dumps({'com.apple.private.security.no-container': True,
                                         'com.apple.security.iokit-user-client-class': ['AGXDeviceUserClient'],
                                         'com.apple.private.logging.admin': True, 'com.apple.private.logging.diagnostic': True,
                                         'com.apple.private.logging.stream': True}))
daemon = OUT / 'adrenoprobed'
subprocess.run(['xcrun', 'clang++', *base[2:], '-std=c++17', '-I', ROOT / 'drivers/Adreno740', '-I', ROOT / 'kits/AdrenoPM4', '-I', VULKAN_INCLUDE,
                '-I', ROOT / 'build/turnip-smoke',
                ROOT / 'drivers/AdrenoMetal/NativeAdrenoProbeDaemon.cpp', '-x', 'objective-c++', '-fobjc-arc',
                ROOT / 'drivers/AdrenoMetal/NativeOsLogExport.mm', '-x', 'none', pm4, '-framework', 'Foundation', '-lz', '-o', daemon], check=True)
subprocess.run(['codesign', '--force', '--sign', '-', '--pagesize', '4096', '--identifier', 'org.blu-sharky.adrenoprobed',
                '--entitlements', entitlements, daemon], check=True)
actual = plistlib.loads(subprocess.check_output(['codesign', '-d', '--entitlements', ':-', str(daemon)], stderr=subprocess.DEVNULL))
assert actual == plistlib.loads(entitlements.read_bytes()), 'the signed entitlement set differs'
subprocess.run(['codesign', '--verify', '--strict', daemon], check=True)
detail = subprocess.run(['codesign', '--display', '--verbose=4', daemon], capture_output=True, text=True, check=True).stderr
daemon_cdhash = re.search(r'^CDHash=([a-f0-9]{40})$', detail, re.M)[1]
assert re.search(r'^Page size=4096$', detail, re.M)
(OUT / 'org.blu-sharky.adrenoprobed.plist').write_bytes(plistlib.dumps(dict(
    Label='org.blu-sharky.adrenoprobed', ProgramArguments=['/private/var/ngpu/bin/adrenoprobed'], RunAtLoad=True,
    KeepAlive=False, ThrottleInterval=30, UserName='root', StandardErrorPath='/dev/null'), fmt=plistlib.FMT_XML))
# launchd may enumerate the directory without our overlay's new names, so the same job is also offered under the name of an existing,
# non-essential RunAtLoad job (the display FDR loader: root, no MachServices): the overlay answers a lookup of that name first.
(OUT / 'com.apple.iomfb_fdr_loader.plist').write_bytes(plistlib.dumps(dict(
    Label='com.apple.iomfb_fdr_loader', ProgramArguments=['/private/var/ngpu/bin/adrenoprobed'], RunAtLoad=True,
    KeepAlive=False, LimitLoadToSessionType='System', ProcessType='Interactive', StandardErrorPath='/dev/null'), fmt=plistlib.FMT_XML))
# Bluetooth is unused on this board; its job is RunAtLoad and was seen to be exec'd on every boot (the exec observer lists bluetoothd).
(OUT / 'com.apple.bluetoothd.plist').write_bytes(plistlib.dumps(dict(
    Label='com.apple.bluetoothd', ProgramArguments=['/private/var/ngpu/bin/adrenoprobed'], RunAtLoad=True, KeepAlive=False,
    ProcessType='Interactive', StandardErrorPath='/dev/null'), fmt=plistlib.FMT_XML))
(OUT / 'trust.json').write_text(json.dumps(dict(cdhash=cdhash, daemon_cdhash=daemon_cdhash, turnip_cdhash=turnip_cdhash, bundle='NativeAdrenoMetal.bundle',
    executable_bytes=exe.stat().st_size, purpose='owner-built plugin and probe daemon; trusted only through an extra owner trust module'),
    indent=2) + '\n')
print('PASS: Adreno plugin bundle and probe daemon built and 4K-signed, CDHashes', cdhash, daemon_cdhash, turnip_cdhash)
