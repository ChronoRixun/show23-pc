// SPDX-License-Identifier: GPL-2.0-or-later
// The centroid UV interpolation in Show 24 PBR shader 3505ee3b, without resources/game data.
#include <array>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include "shader_recompiler/backend/spirv/emit_spirv.h"
#include "shader_recompiler/frontend/decode.h"
#include "shader_recompiler/frontend/translate/translate.h"
#include "shader_recompiler/ir/ir_emitter.h"
#include "shader_recompiler/ir/passes/ir_passes.h"
#include "shader_recompiler/profile.h"

// Keep this test independent of the older renderer-test stubs on the stable line.
#include <cstdlib>
#include <chrono>
#include <cstdint>
#include <cstddef>
#include "bbport_toggles.h"
#include "bbport_waitstats.h"
// Renderer tests have no guest process. Clock/host-thread services work; guest accesses abort.
extern "C" {
__thread sigjmp_buf* runtime_fault_recover = nullptr;
#ifdef _WIN32
int bb_setjmp(sigjmp_buf) { std::abort(); }
void bb_longjmp(sigjmp_buf, int) { std::abort(); }
#endif
uint64_t runtime_disabled_optimizations = 0;
uint64_t runtime_tsc_frequency() { return 1000000000; }
int runtime_file_translate(const char*, char*, size_t) { std::abort(); }
uint64_t runtime_memory_clamp(uintptr_t, uint64_t) { std::abort(); }
uint64_t runtime_process_time_us() { return std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::steady_clock::now().time_since_epoch()).count(); }
int runtime_memory_region(uintptr_t, uintptr_t*, uintptr_t*, int*) { std::abort(); }
void runtime_memory_set_gpu_hooks(void (*)(uintptr_t, uint64_t),
    void (*)(uintptr_t, uint64_t), void (*)(uintptr_t, uint64_t)) { std::abort(); }
void runtime_thread_attach_host(const char*) {}
uint64_t runtime_wait_begin() { return 0; }
void runtime_wait_end(const char*, uint64_t) {}
#ifdef _WIN32
int32_t runtime_thread_spawn(void**, void* __attribute__((sysv_abi)) (*)(void*), void*, uint64_t,
                             const char*) { std::abort(); }
int32_t runtime_thread_join_spawned(void*, void**) { std::abort(); }
#endif
void runtime_memory_gpu_protect(uintptr_t, uint64_t, int, int) { std::abort(); }
void runtime_restart() { std::abort(); }
int runtime_finish_writing(unsigned, void (*)(void)) { std::abort(); }
uint64_t runtime_process_time_counter() { return runtime_process_time_us() * 1000; }
int32_t* runtime_errno() { std::abort(); }
int runtime_memory_write_backing(uintptr_t, const void*, uint64_t) { std::abort(); }
}

int main(int argc, char** argv) {
    using namespace Shader;
    Info info{};
    info.hw_stage = HwStage::Fragment;
    info.sw_stage = SwStage::Fragment;
    RuntimeInfo runtime{};
    runtime.Initialize(HwStage::Fragment, SwStage::Fragment);
    runtime.hw.fs.addr_flags.persp_center_ena = 1;
    runtime.hw.fs.addr_flags.persp_centroid_ena = 1;
    runtime.hw.fs.en_flags = runtime.hw.fs.addr_flags;
    runtime.hw.fs.num_inputs = 1;
    runtime.props.num_allocated_vgprs = 64;
    // Original GCN instructions at 0x48,84,88,8c,b4,bc,c0,d0,ec,f0.
    std::vector<u32> code{0xc8120202u, 0xc82e0200u, 0xc83e0302u, 0xc8320300u,
                          0xd282000eu, 0x04121702u, 0xc82e0201u, 0xc8260301u,
                          0x3e1e050cu, 0x3e1c070bu, 0x3e1e0709u};
    const std::string mode = argc > 2 ? argv[2] : "pascal";
    if (mode == "no-centroid") runtime.hw.fs.addr_flags.persp_centroid_ena = 0;
    if (mode == "default") runtime.hw.fs.inputs[0].is_default = true;
    std::array<u32, 2> output_regs{14, 15};
    if (mode == "fixture") {
        if (argc < 4) return 2;
        std::ifstream fixture(argv[3], std::ios::binary | std::ios::ate);
        const auto size = fixture.tellg();
        if (size < 12 || size % 4) return 3;
        code.resize((static_cast<size_t>(size) - 8) / 4);
        fixture.seekg(0);
        fixture.read(reinterpret_cast<char*>(output_regs.data()), 8);
        fixture.read(reinterpret_cast<char*>(code.data()), code.size()*4);
        if (!fixture) return 3;
        runtime.hw.fs.num_inputs = 6;
        for (u32 i = 0; i < 6; ++i) runtime.hw.fs.inputs[i].param_index = i;
        info.fs_interpolation[0].primary = Qualifier::Smooth;
    }
    if (mode == "unmatched") code[9] = 0x3e1c010bu; // Center i instead of centroid j.
    const bool p0_only = mode == "p0" || mode == "p0-center";
    if (mode == "p0-center") {
        code.resize(1);
        code.push_back(0xc8000000u | (30u << 18)); // P1 attr0.x -> v30, center i.
        code.push_back(0xc8010001u | (30u << 18)); // P2 attr0.x -> v30, center j.
    }
    Gcn::GcnCodeSlice slice(code.data(), code.data()+(mode == "p0" ? 1 : code.size()));
    Gcn::GcnDecodeContext decoder;
    std::vector<Gcn::GcnInst> instructions;
    while (!slice.atEnd()) instructions.push_back(decoder.decodeInstruction(slice));
    Common::ObjectPool<IR::Inst> pool;
    IR::Block block(pool);
    Profile profile{}; // Neither per-vertex fragment extension: Pascal.
    profile.supported_spirv = 0x00010600;
    profile.support_int64 = true;
    profile.supports_fragment_shader_barycentric = mode == "khr";
    profile.supports_amd_shader_explicit_vertex_parameter = mode == "amd";
    Gcn::Translator translator(info, runtime, profile);
    translator.Translate(&block, 0, IR::Condition::True, instructions);
    translator.EmitPrologue(&block);
    IR::IREmitter ir(block);
    ir.SetAttribute(IR::Attribute::RenderTarget0,
                    ir.GetVectorReg<IR::F32>(p0_only ? IR::VectorReg::V4 :
                        static_cast<IR::VectorReg>(output_regs[0])), 0);
    if (!p0_only) {
        ir.SetAttribute(IR::Attribute::RenderTarget0,
                        ir.GetVectorReg<IR::F32>(static_cast<IR::VectorReg>(output_regs[1])), 1);
        // Center and centroid components share an input location; do not decorate it Centroid.
        ir.SetAttribute(IR::Attribute::RenderTarget0, ir.GetAttribute(IR::Attribute::Param0, 0), 2);
    }
    const bool guarded = mode.starts_with("guarded-");
    if (!guarded) {
        ir.SetAttribute(IR::Attribute::RenderTarget0, mode == "escaped"
                            ? ir.GetVectorReg<IR::F32>(IR::VectorReg::V11) : mode == "raw-centroid"
                            ? ir.GetVectorReg<IR::F32>(IR::VectorReg::V2) : ir.Imm32(1.0f), 3);
        ir.Epilogue();
    }
    IR::Program program(info);
    program.blocks.push_back(&block);
    program.post_order_blocks.push_back(&block);
    program.syntax_list.push_back({.data = {.block = &block},
                                   .type = IR::AbstractSyntaxNode::Type::Block});
    program.syntax_list.push_back({.type = IR::AbstractSyntaxNode::Type::Return});
    IR::Block first_body(pool), first_merge(pool), second_body(pool), second_merge(pool);
    IR::Inst* guarded_phi = nullptr;
    if (guarded) {
        // Show 23 leaves P0 + i*P10 in a temporary VGPR after completing centroid UVs.
        // Two consecutive if(c)/if(!c) assignments overwrite that register on every path,
        // but the initial value remains syntactically live through nested SSA phis.
        const auto p0 = ir.GetAttribute(IR::Attribute::Param0, 3, IR::AttributeIndexDeferredVertex);
        const auto p1 = ir.GetAttribute(IR::Attribute::Param0, 3, IR::AttributeIndexDeferredVertex + 1);
        const auto i = ir.GetAttribute(IR::Attribute::BaryCoordSmoothCentroid, 0);
        const auto partial = ir.BitCast<IR::U32>(IR::F32{ir.FPFma(ir.FPSub(p1, p0), i, p0)});
        auto condition = ir.GetAttributeU1(IR::Attribute::IsFrontFace);
        if (mode == "guarded-reversed") condition = ir.LogicalNot(condition);
        const auto first_condition = ir.ConditionRef(condition);
        block.AddBranch(&first_body);
        block.AddBranch(&first_merge);
        first_body.AddBranch(&first_merge);
        first_merge.AppendNewInst(IR::Opcode::Phi, {});
        guarded_phi = &first_merge.back();
        guarded_phi->SetFlags(IR::Type::U32);
        guarded_phi->AddPhiOperand(&block, partial);
        guarded_phi->AddPhiOperand(&first_body, IR::Value{0x3e800000u}); // 0.25f
        IR::IREmitter merge_ir(first_merge);
        auto next_condition = mode == "guarded-same-condition" ? condition : merge_ir.LogicalNot(condition);
        if (mode == "guarded-unrelated") {
            next_condition = merge_ir.FPGreaterThan(merge_ir.GetAttribute(IR::Attribute::FragCoord, 0),
                                                   merge_ir.Imm32(0.0f));
        }
        const auto second_condition = merge_ir.ConditionRef(next_condition);
        if (mode == "guarded-live") {
            merge_ir.SetAttribute(IR::Attribute::RenderTarget0,
                                  merge_ir.BitCast<IR::F32>(IR::U32{IR::Value{guarded_phi}}), 2);
        }
        first_merge.AddBranch(&second_body);
        first_merge.AddBranch(&second_merge);
        second_body.AddBranch(&second_merge);
        second_merge.AppendNewInst(IR::Opcode::Phi, {});
        auto& result = second_merge.back();
        result.SetFlags(IR::Type::U32);
        result.AddPhiOperand(&first_merge, IR::Value{guarded_phi});
        result.AddPhiOperand(&second_body, IR::Value{0x3f400000u}); // 0.75f
        IR::IREmitter finish(second_merge);
        finish.SetAttribute(IR::Attribute::RenderTarget0,
                            finish.BitCast<IR::F32>(IR::U32{IR::Value{&result}}), 3);
        finish.Epilogue();
        using Node = IR::AbstractSyntaxNode;
        program.blocks = {&block, &first_body, &first_merge, &second_body, &second_merge};
        program.post_order_blocks = {&second_merge, &second_body, &first_merge, &first_body, &block};
        program.syntax_list = {
            {.data = {.block = &block}, .type = Node::Type::Block},
            {.data = {.if_node = {first_condition, &first_body, &first_merge}}, .type = Node::Type::If},
            {.data = {.block = &first_body}, .type = Node::Type::Block},
            {.data = {.end_if = {&first_merge}}, .type = Node::Type::EndIf},
            {.data = {.block = &first_merge}, .type = Node::Type::Block},
            {.data = {.if_node = {second_condition, &second_body, &second_merge}}, .type = Node::Type::If},
            {.data = {.block = &second_body}, .type = Node::Type::Block},
            {.data = {.end_if = {&second_merge}}, .type = Node::Type::EndIf},
            {.data = {.block = &second_merge}, .type = Node::Type::Block},
            {.type = Node::Type::Return},
        };
    }
    Optimization::SsaRewritePass(program);
    Optimization::ConstantPropagationPass(program.post_order_blocks);
    Optimization::DeadCodeEliminationPass(program);
    for (auto& inst : block.Instructions()) {
        if (mode == "commuted" && (inst.GetOpcode() == IR::Opcode::FPAdd32 ||
                                   inst.GetOpcode() == IR::Opcode::FPMul32)) {
            const auto a = inst.Arg(0), b = inst.Arg(1);
            inst.SetArg(0, b); inst.SetArg(1, a);
        }
        if (mode == "fma" && inst.GetOpcode() == IR::Opcode::FPAdd32) {
            auto* mul = inst.Arg(0).TryInst();
            if (mul && mul->GetOpcode() == IR::Opcode::FPMul32) {
                IR::IREmitter fused(block, IR::Block::InstructionList::s_iterator_to(inst));
                inst.ReplaceUsesWith(fused.FPFma(IR::F32{mul->Arg(0)}, IR::F32{mul->Arg(1)},
                                                IR::F32{inst.Arg(1)}));
            }
        }
    }
    if (mode != "amd" && mode != "khr") Optimization::LowerManualInterpolation(program, runtime);
    if (guarded && (!guarded_phi->Arg(0).IsImmediate() || guarded_phi->Arg(0).U32() != 0 ||
                    guarded_phi->Arg(1).U32() != 0x3e800000u)) return 8;
    Optimization::ConstantPropagationPass(program.post_order_blocks);
    Optimization::DeadCodeEliminationPass(program);
    Optimization::CollectShaderInfoPass(program, profile);
    u32 centroid = 0;
    for (const auto& inst : block.Instructions()) {
        if (inst.GetOpcode() == IR::Opcode::GetAttribute &&
            IR::IsParam(inst.Arg(0).Attribute())) {
            const auto index = inst.Arg(2).U32();
            if (index == IR::AttributeIndexCentroid) ++centroid;
            if (index >= IR::AttributeIndexDeferredVertex) return 4;
        }
    }
    const bool pascal = mode != "amd" && mode != "khr" && !p0_only;
    if (centroid != (pascal ? 2u : 0u)) return 5;
    if (info.fs_interpolation[0].primary != (p0_only ? (mode == "p0-center" ? Qualifier::Smooth : Qualifier::Flat) :
                                           pascal ? Qualifier::Smooth : Qualifier::PerVertex)) return 6;
    runtime.hw.fs.color_buffers[0].num_format = AmdGpu::NumberFormat::Float;
    Backend::Bindings bindings{};
    const auto spv = Backend::SPIRV::EmitSPIRV(profile, runtime, program, bindings);
    const std::filesystem::path path = argc > 1 ? argv[1] : "pascal-interpolation.spv";
    std::ofstream out(path, std::ios::binary);
    out.write(reinterpret_cast<const char*>(spv.data()), spv.size()*sizeof(u32));
    if (!out) return 7;
    std::printf("PASS %s: %u centroid components, %zu SPIR-V words\n", mode.c_str(), centroid, spv.size());
}
