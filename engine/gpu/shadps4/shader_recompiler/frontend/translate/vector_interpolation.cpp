// SPDX-FileCopyrightText: Copyright 2024 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

#include <cstdio>
#include <unordered_set>
#include <utility>
#include <vector>
#include "shader_recompiler/frontend/translate/translate.h"
#include "shader_recompiler/ir/passes/ir_passes.h"
#include "shader_recompiler/profile.h"

namespace Shader::Gcn {

using Interpolation = Info::Interpolation;

static Interpolation GetInterpolation(IR::Attribute attribute) {
    switch (attribute) {
    case IR::Attribute::BaryCoordNoPersp:
        return {Qualifier::NoPerspective, Qualifier::None};
    case IR::Attribute::BaryCoordNoPerspCentroid:
        return {Qualifier::NoPerspective, Qualifier::Centroid};
    case IR::Attribute::BaryCoordNoPerspSample:
        return {Qualifier::NoPerspective, Qualifier::Sample};
    case IR::Attribute::BaryCoordSmooth:
        return {Qualifier::Smooth, Qualifier::None};
    case IR::Attribute::BaryCoordSmoothCentroid:
        return {Qualifier::Smooth, Qualifier::Centroid};
    case IR::Attribute::BaryCoordSmoothSample:
        return {Qualifier::Smooth, Qualifier::Sample};
    case IR::Attribute::BaryCoordPullModel:
        return {Qualifier::Smooth, Qualifier::None};
    default:
        UNREACHABLE_MSG("Unhandled barycentric attribute {}", NameOf(attribute));
    }
}

static constexpr std::array DefaultValTable = {
    std::array{0.0f, 0.0f, 0.0f, 0.0f},
    std::array{0.0f, 0.0f, 0.0f, 1.0f},
    std::array{1.0f, 1.0f, 1.0f, 0.0f},
    std::array{1.0f, 1.0f, 1.0f, 1.0f},
};

void Translator::EmitVectorInterpolation(const GcnInst& inst) {
    switch (inst.opcode) {
        // VINTRP
    case Opcode::V_INTERP_P1_F32:
        return V_INTERP_P1_F32(inst);
    case Opcode::V_INTERP_P2_F32:
        return V_INTERP_P2_F32(inst);
    case Opcode::V_INTERP_MOV_F32:
        return V_INTERP_MOV_F32(inst);
    default:
        LogMissingOpcode(inst);
    }
}

// VINTRP

void Translator::V_INTERP_P1_F32(const GcnInst& inst) {
    if (!profile.needs_manual_interpolation) {
        return;
    }
    const u32 attr_index = inst.control.vintrp.attr;
    const auto& attr = runtime_info.hw.fs.inputs[attr_index];
    if (attr.IsDefault()) {
        return;
    }
    // VDST = P10 * VSRC + P0
    const IR::Attribute attrib = IR::Attribute::Param0 + attr_index;
    const IR::F32 p0 = ir.GetAttribute(attrib, inst.control.vintrp.chan, 0);
    const IR::F32 p1 = ir.GetAttribute(attrib, inst.control.vintrp.chan, 1);
    const IR::F32 i = GetSrc<IR::F32>(inst.src[0]);
    const IR::F32 result = ir.FPFma(ir.FPSub(p1, p0), i, p0);
    SetDst(inst.dst[0], result);
}

void Translator::V_INTERP_P2_F32(const GcnInst& inst) {
    const u32 attr_index = inst.control.vintrp.attr;
    const IR::Attribute attrib = IR::Attribute::Param0 + attr_index;
    const auto& attr = runtime_info.hw.fs.inputs[attr_index];
    auto& interp = info.fs_interpolation[attr_index];
    if (attr.IsDefault()) {
        SetDst(inst.dst[0],
               ir.Imm32(DefaultValTable[attr.default_value][inst.control.vintrp.chan]));
        return;
    }
    ASSERT(!attr.is_flat);
    if (!profile.needs_manual_interpolation) {
        interp = GetInterpolation(vgpr_to_interp[inst.src[0].code]);
        SetDst(inst.dst[0], ir.GetAttribute(attrib, inst.control.vintrp.chan));
        return;
    }
    // VDST = P20 * VSRC + VDST
    const IR::F32 p0 = ir.GetAttribute(attrib, inst.control.vintrp.chan, 0);
    const IR::F32 p2 = ir.GetAttribute(attrib, inst.control.vintrp.chan, 2);
    const IR::F32 j = GetSrc<IR::F32>(inst.src[0]);
    const IR::F32 result = ir.FPFma(ir.FPSub(p2, p0), j, GetSrc<IR::F32>(inst.dst[0]));
    interp.primary = Qualifier::PerVertex;
    SetDst(inst.dst[0], result);
}

void Translator::V_INTERP_MOV_F32(const GcnInst& inst) {
    const u32 attr_index = inst.control.vintrp.attr;
    const IR::Attribute attrib = IR::Attribute::Param0 + attr_index;
    const auto& attr = runtime_info.hw.fs.inputs[attr_index];
    auto& interp = info.fs_interpolation[attr_index];
    const u32 src_select = inst.src[0].code;
    ASSERT_MSG(src_select < 3, "Invalid V_INTERP_MOV_F32 selector {}", src_select);
    if (!attr.is_flat && !profile.supports_amd_shader_explicit_vertex_parameter &&
        !profile.supports_fragment_shader_barycentric) {
        // Preserve the vertex expression until SSA exposes its users. The lowering below
        // recognizes manual centroid interpolation; arbitrary vertex reads remain unsupported.
        const auto vertex = [&](u32 index) {
            return ir.GetAttribute(attrib, inst.control.vintrp.chan,
                                   IR::AttributeIndexDeferredVertex + index);
        };
        IR::F32 result = vertex((src_select + 1) % 3);
        if (src_select != 2) {
            result = ir.FPSub(result, vertex(0));
        } else {
            // Preserve the legacy P0 qualifier ordering if this is not a matched expression.
            interp.primary = Qualifier::Flat;
        }
        SetDst(inst.dst[0], result);
        return;
    }
    ASSERT(attr.is_flat || src_select == 2 ||
           profile.supports_amd_shader_explicit_vertex_parameter ||
           profile.supports_fragment_shader_barycentric);
    if (profile.supports_amd_shader_explicit_vertex_parameter ||
        profile.supports_fragment_shader_barycentric) {
        // VSRC 0=P10, 1=P20, 2=P0
        interp.primary = Qualifier::PerVertex;
        IR::F32 result = ir.GetAttribute(attrib, inst.control.vintrp.chan, (src_select + 1) % 3);
        if (src_select != 2 && !attr.IsPassthrough()) {
            const IR::F32 p0 = ir.GetAttribute(attrib, inst.control.vintrp.chan, 0);
            result = ir.FPSub(result, p0);
        }
        SetDst(inst.dst[0], result);
    } else {
        interp.primary = Qualifier::Flat;
        SetDst(inst.dst[0], ir.GetAttribute(attrib, inst.control.vintrp.chan));
    }
}

} // namespace Shader::Gcn

namespace Shader::Optimization {
namespace {
IR::Inst* Instruction(IR::Value value, IR::Opcode opcode) {
    auto* inst = value.TryInst();
    return inst && inst->GetOpcode() == opcode ? inst : nullptr;
}

bool MultiplyAdd(IR::Inst* inst, IR::Value& a, IR::Value& b, IR::Value& c) {
    if (!inst) {
        return false;
    }
    if (inst->GetOpcode() == IR::Opcode::FPFma32) {
        a = inst->Arg(0); b = inst->Arg(1); c = inst->Arg(2);
        return true;
    }
    if (inst->GetOpcode() == IR::Opcode::FPAdd32) {
        for (u32 i = 0; i < 2; ++i) {
            if (auto* mul = Instruction(inst->Arg(i), IR::Opcode::FPMul32)) {
                a = mul->Arg(0); b = mul->Arg(1); c = inst->Arg(1 - i);
                return true;
            }
        }
    }
    return false;
}

IR::Inst* Vertex(IR::Value value, u32 index) {
    auto* inst = Instruction(value, IR::Opcode::GetAttribute);
    return inst && IR::IsParam(inst->Arg(0).Attribute()) &&
                   inst->Arg(2).U32() == IR::AttributeIndexDeferredVertex + index
               ? inst : nullptr;
}

bool SameComponent(IR::Inst* a, IR::Inst* b) {
    return a && b && a->Arg(0) == b->Arg(0) && a->Arg(1) == b->Arg(1);
}

bool CentroidTerm(IR::Value a, IR::Value b, IR::Inst* p0, u32 vertex) {
    // (Pn - P0) * centroid.{i,j}; multiplication may commute.
    for (u32 i = 0; i < 2; ++i) {
        auto* delta = Instruction(i ? b : a, IR::Opcode::FPSub32);
        auto* bary = Instruction(i ? a : b, IR::Opcode::GetAttribute);
        if (delta && bary &&
            bary->Arg(0).Attribute() == IR::Attribute::BaryCoordSmoothCentroid &&
            bary->Arg(1).U32() == vertex - 1 &&
            SameComponent(Vertex(delta->Arg(0), vertex), p0) &&
            SameComponent(Vertex(delta->Arg(1), 0), p0)) {
            return true;
        }
    }
    return false;
}

IR::Inst* ManualCentroid(IR::Inst& inst) {
    IR::Value a, b, partial, i, j, base;
    if (!MultiplyAdd(&inst, a, b, partial) ||
        !MultiplyAdd(partial.TryInst(), i, j, base)) {
        return nullptr;
    }
    auto* p0 = Vertex(base, 0);
    if (p0 && ((CentroidTerm(a, b, p0, 2) && CentroidTerm(i, j, p0, 1)) ||
               (CentroidTerm(a, b, p0, 1) && CentroidTerm(i, j, p0, 2)))) {
        return p0;
    }
    return nullptr;
}

// The structured if condition without ConditionRef/LogicalNot wrappers, and its polarity.
std::pair<IR::Value, bool> CanonicalCondition(IR::Value value) {
    bool inverted = false;
    while (auto* inst = value.TryInst()) {
        const auto opcode = inst->GetOpcode();
        if (opcode != IR::Opcode::ConditionRef && opcode != IR::Opcode::LogicalNot) {
            break;
        }
        inverted ^= opcode == IR::Opcode::LogicalNot;
        value = inst->Arg(0);
    }
    return {value, inverted};
}

bool DependsOnDeferredInterpolation(IR::Value value) {
    std::vector<IR::Inst*> pending;
    std::unordered_set<IR::Inst*> visited;
    if (auto* inst = value.TryInst()) {
        pending.push_back(inst);
    }
    while (!pending.empty()) {
        auto* inst = pending.back();
        pending.pop_back();
        if (!visited.insert(inst).second) {
            continue;
        }
        if (inst->GetOpcode() == IR::Opcode::GetAttribute &&
            (inst->Arg(0).Attribute() == IR::Attribute::BaryCoordSmoothCentroid ||
             (IR::IsParam(inst->Arg(0).Attribute()) &&
              inst->Arg(2).U32() >= IR::AttributeIndexDeferredVertex))) {
            return true;
        }
        for (size_t i = 0; i < inst->NumArgs(); ++i) {
            if (auto* arg = inst->Arg(i).TryInst()) {
                pending.push_back(arg);
            }
        }
    }
    return false;
}

// A temporary register can keep a partial manual interpolation alive through two consecutive
// structured ifs with complementary conditions: if (c) { r = x; } if (!c) { r = y; }. The
// first merge phi's skipped input is only observable when both bodies are skipped, which is
// impossible. Replace that input with zero (keeping the phi, so SSA dominance is unchanged).
u32 PruneComplementaryIfInputs(IR::Program& program) {
    struct Guard {
        IR::Block* header;
        IR::Block* merge;
        std::pair<IR::Value, bool> condition;
    };
    std::vector<Guard> guards;
    IR::Block* header = nullptr;
    for (const auto& node : program.syntax_list) {
        if (node.type == IR::AbstractSyntaxNode::Type::Block) {
            header = node.data.block;
            continue;
        }
        if (node.type != IR::AbstractSyntaxNode::Type::If || !header) {
            continue;
        }
        const auto& branch = node.data.if_node;
        const auto successors = header->ImmSuccessors();
        if (successors.size() == 2 && successors[0] != successors[1] &&
            (successors[0] == branch.body || successors[0] == branch.merge) &&
            (successors[1] == branch.body || successors[1] == branch.merge) &&
            branch.body != branch.merge) {
            guards.push_back({header, branch.merge, CanonicalCondition(branch.cond)});
        }
    }
    u32 count = 0;
    for (const auto& first : guards) {
        for (const auto& second : guards) {
            if (first.merge != second.header || first.header == second.header ||
                first.condition.first != second.condition.first ||
                first.condition.second == second.condition.second) {
                continue;
            }
            for (auto& outer : second.merge->Instructions()) {
                if (outer.GetOpcode() != IR::Opcode::Phi) {
                    continue;
                }
                for (size_t arg = 0; arg < outer.NumArgs(); ++arg) {
                    if (outer.PhiBlock(arg) != second.header) {
                        continue;
                    }
                    auto* inner = Instruction(outer.Arg(arg), IR::Opcode::Phi);
                    if (!inner || inner->GetParent() != first.merge || inner->NumArgs() != 2 ||
                        inner->UseCount() != 1) {
                        continue;
                    }
                    for (size_t skipped = 0; skipped < 2; ++skipped) {
                        if (inner->PhiBlock(skipped) != first.header ||
                            inner->PhiBlock(1 - skipped) == first.header ||
                            !DependsOnDeferredInterpolation(inner->Arg(skipped))) {
                            continue;
                        }
                        if (inner->Type() == IR::Type::U32) {
                            inner->SetArg(skipped, IR::Value{0u});
                        } else if (inner->Type() == IR::Type::F32) {
                            inner->SetArg(skipped, IR::Value{0.0f});
                        } else {
                            continue;
                        }
                        ++count;
                    }
                }
            }
        }
    }
    return count;
}

bool HasUnloweredInterpolation(IR::Program& program,
                               const std::array<bool, IR::NumParams>& lowered) {
    for (auto* block : program.blocks) {
        for (auto& inst : block->Instructions()) {
            if (inst.GetOpcode() != IR::Opcode::GetAttribute) {
                continue;
            }
            const auto attr = inst.Arg(0).Attribute();
            if (attr == IR::Attribute::BaryCoordSmoothCentroid) {
                return true;
            }
            if (IR::IsParam(attr) && inst.Arg(2).U32() >= IR::AttributeIndexDeferredVertex &&
                (inst.Arg(2).U32() != IR::AttributeIndexDeferredVertex ||
                 lowered[u32(attr) - u32(IR::Attribute::Param0)])) {
                return true;
            }
        }
    }
    return false;
}
} // namespace

void LowerManualInterpolation(IR::Program& program, const RuntimeInfo& runtime_info) {
    std::array<bool, IR::NumParams> lowered{};
    u32 count = 0;
    for (auto* block : program.blocks) {
        for (auto& inst : block->Instructions()) {
            auto* p0 = ManualCentroid(inst);
            if (!p0) {
                continue;
            }
            const auto attr = p0->Arg(0).Attribute();
            const auto param = u32(attr) - u32(IR::Attribute::Param0);
            auto& interpolation = program.info.fs_interpolation[param];
            // Other components may use center interpolation of this same smooth varying.
            if (!runtime_info.hw.fs.addr_flags.persp_centroid_ena ||
                runtime_info.hw.fs.inputs[param].IsDefault() ||
                (interpolation.primary != Qualifier::None &&
                 interpolation.primary != Qualifier::Flat &&
                 interpolation.primary != Qualifier::Smooth)) {
                continue;
            }
            interpolation.primary = Qualifier::Smooth;
            IR::IREmitter ir{*block, IR::Block::InstructionList::s_iterator_to(inst)};
            inst.ReplaceUsesWith(ir.GetAttribute(attr, p0->Arg(1).U32(),
                                                IR::AttributeIndexCentroid));
            lowered[param] = true;
            ++count;
        }
    }
    if (count) {
        DeadCodeEliminationPass(program);
        std::printf("Shader: Pascal centroid interpolation, %u components in %016llx\n", count,
                    static_cast<unsigned long long>(program.info.pgm_hash));
    }
    if (HasUnloweredInterpolation(program, lowered)) {
        if (const u32 pruned = PruneComplementaryIfInputs(program)) {
            DeadCodeEliminationPass(program);
            std::printf("Shader: Pascal pruned %u unreachable interpolation inputs in %016llx\n",
                        pruned, static_cast<unsigned long long>(program.info.pgm_hash));
        }
    }
    // Do not silently flatten unrelated per-vertex operations. Retain the old standalone-P0
    // fallback, and reject any raw delta or mixed flat/centroid use left after the rewrite.
    for (auto* block : program.blocks) {
        for (auto& inst : block->Instructions()) {
            if (inst.GetOpcode() != IR::Opcode::GetAttribute) {
                continue;
            }
            ASSERT_MSG(inst.Arg(0).Attribute() != IR::Attribute::BaryCoordSmoothCentroid,
                       "Unsupported raw centroid barycentrics in shader {:#x}", program.info.pgm_hash);
            if (!IR::IsParam(inst.Arg(0).Attribute()) ||
                inst.Arg(2).U32() < IR::AttributeIndexDeferredVertex) {
                continue;
            }
            const auto param = u32(inst.Arg(0).Attribute()) - u32(IR::Attribute::Param0);
            ASSERT_MSG(inst.Arg(2).U32() == IR::AttributeIndexDeferredVertex && !lowered[param],
                       "Unsupported raw vertex interpolation in shader {:#x}", program.info.pgm_hash);
            inst.SetArg(2, IR::Value{0u});
        }
    }
}
} // namespace Shader::Optimization
