#include <algorithm>
#include <array>
#include <cstdint>
#include <string>
#include <stdexcept>
#include <utility>
#include <vector>

#include "ramulator/controller/controller_base.h"
#include "ramulator/controller/refresh/i_refresh_manager.h"
#include "ramulator/dram/node.h"

namespace Ramulator {

// DDR5 FGR same-bank refresh baseline: round-robin bank IDs in each rank.
// Reuses existing REFsb/PREsb bank targeting and DRAM timing constraints.
// nREFI remains the normal-mode all-bank interval; every bank-ID set needs
// twice that refresh frequency in FGR: REFsb interval = nREFI/(2*banks_per_BG).
// Micron DDR5 core datasheet, Table 182: tREFIsb = tREFI/(2*n).
// No dynamic temperature, postponement/pull-in, mode-register transition,
// retention/error, or ECC model is added by this manager.
class DDR5SameBankRefresh : public IRefreshManager, public Implementation {
  RAMULATOR_REGISTER_IMPLEMENTATION(IRefreshManager, DDR5SameBankRefresh, "DDR5SameBank")

 private:
  ControllerBase* m_ctrl = nullptr;
  int m_command = -1;
  Clk_t m_nrefi = 0;
  Clk_t m_divisor = 0;
  Clk_t m_event = 1;
  Clk_t m_next_due = 0;
  size_t m_next_bank = 0;
  std::vector<std::vector<AddrVec_t>> m_rank_targets;

  static constexpr int BA_COUNT = 4;
  std::string m_policy;
  int m_max_gap_slots = 5;
  int m_bank_level = -1;
  std::array<Clk_t, BA_COUNT> m_last_slot{};
  std::array<bool, BA_COUNT> m_refreshed{};
  std::array<uint64_t, BA_COUNT> m_admitted{};

  bool can_choose(int chosen) const {
    if (m_refreshed[chosen] || m_event - m_last_slot[chosen] > m_max_gap_slots) {
      return false;
    }
    // Earliest-deadline order is feasible iff each remaining BA fits in its slot.
    std::array<Clk_t, BA_COUNT - 1> deadlines{};
    size_t count = 0;
    for (int ba = 0; ba < BA_COUNT; ++ba) {
      if (ba != chosen && !m_refreshed[ba]) {
        deadlines[count++] = m_last_slot[ba] + m_max_gap_slots;
      }
    }
    std::sort(deadlines.begin(), deadlines.begin() + count);
    for (size_t offset = 0; offset < count; ++offset) {
      if (m_event + 1 + static_cast<Clk_t>(offset) > deadlines[offset]) {
        return false;
      }
    }
    return true;
  }

  int choose_bank() const {
    std::array<uint64_t, BA_COUNT> score{};
    if (m_policy == "history" || m_policy == "hybrid") {
      score = m_admitted;
    }
    if (m_policy == "queue" || m_policy == "hybrid") {
      const auto count_pending = [&](ReqBuffer& buffer) {
        for (const auto& req : buffer) {
          ++score.at(req.addr_vec[m_bank_level]);
        }
      };
      count_pending(m_ctrl->m_read_buffer);
      count_pending(m_ctrl->m_write_buffer);
      count_pending(m_ctrl->m_active_buffer);
    }
    int best = -1;
    for (int ba = 0; ba < BA_COUNT; ++ba) {
      if (can_choose(ba) && (best < 0 || score[ba] < score[best] ||
          (score[ba] == score[best] && m_last_slot[ba] < m_last_slot[best]))) {
        best = ba;
      }
    }
    if (best < 0) {
      throw std::runtime_error("DDR5SameBank: no feasible BA under refresh gap constraint");
    }
    return best;
  }

  Clk_t due(Clk_t event) const {
    // Absolute rational deadlines avoid truncation drift (9375/8 is fractional).
    return (event * m_nrefi + m_divisor - 1) / m_divisor;
  }

  void init() override {
    RAMULATOR_PARSE_PARAM(m_policy, std::string, "policy").default_val("rr");
    RAMULATOR_PARSE_PARAM(m_max_gap_slots, int, "max_gap_slots").default_val(5);
    if (m_policy != "rr" && m_policy != "queue" && m_policy != "history" && m_policy != "hybrid") {
      throw std::runtime_error("DDR5SameBank: policy must be rr, queue, history or hybrid");
    }
    if (m_max_gap_slots < 4 || m_max_gap_slots > 7) {
      throw std::runtime_error("DDR5SameBank: max_gap_slots must be in [4, 7]");
    }
    m_ctrl = cast_parent<ControllerBase>();
    const auto& info = *m_ctrl->m_device.m_spec;
    if (info.standard_name != "DDR5") {
      throw std::runtime_error("DDR5SameBank requires the DDR5 device model");
    }
    m_command = info.get_command_id("REFsb");
    if (info.bank_targets[m_command] != BankTarget::SameBank) {
      throw std::runtime_error("DDR5SameBank requires same-bank REFsb targeting");
    }
    const int banks_per_bg = info.get_level_size("Bank");
    const int bank_groups = info.get_level_size("BankGroup");
    m_nrefi = info.get_timing_value("nREFI");
    m_divisor = 2 * banks_per_bg;
    if (banks_per_bg <= 0 || bank_groups <= 0 || m_nrefi < m_divisor ||
        m_nrefi / m_divisor < info.get_timing_value("nRFCsb")) {
      throw std::runtime_error("DDR5SameBank: REFsb cadence is too short for nRFCsb");
    }
    const int rank_level = info.get_level_id("Rank");
    const int bg_level = info.get_level_id("BankGroup");
    const int bank_level = info.get_level_id("Bank");
    m_ctrl->m_device.m_root->for_each_at_level(rank_level, [&](DRAMNode* rank) {
      AddrVec_t base(info.level_count, -1);
      for (auto* node = rank; node != nullptr; node = node->m_parent_node) {
        base[node->m_level] = node->m_node_id;
      }
      // A wildcard is required by the existing same-bank state/timing dispatch.
      base[bg_level] = -1;
      std::vector<AddrVec_t> targets;
      for (int bank = 0; bank < banks_per_bg; ++bank) {
        auto target = base;
        target[bank_level] = bank;
        if (m_ctrl->m_device.get_target_banks(m_command, target).size() !=
            static_cast<size_t>(bank_groups)) {
          throw std::runtime_error("DDR5SameBank: unexpected REFsb target coverage");
        }
        targets.push_back(std::move(target));
      }
      m_rank_targets.push_back(std::move(targets));
    });
    if (m_rank_targets.empty()) {
      throw std::runtime_error("DDR5SameBank: no ranks found");
    }
    if (m_policy != "rr" && (m_rank_targets.size() != 1 || banks_per_bg != BA_COUNT)) {
      throw std::runtime_error("Adaptive DDR5SameBank expects one rank and four BA values");
    }
    m_bank_level = bank_level;
    for (int ba = 0; ba < BA_COUNT; ++ba) {
      m_last_slot[ba] = ba + 1 - BA_COUNT;
    }
    m_next_due = due(m_event);
  }

  void on_enqueue(const Request& req) override {
    if (m_policy == "history" || m_policy == "hybrid") {
      ++m_admitted.at(req.addr_vec[m_bank_level]);
    }
  }

  void tick() override {
    if (m_ctrl->m_clk < m_next_due) {
      return;
    }
    if (m_policy != "rr") {
      // A refresh must be issued within its nominal slot. A pending request at
      // this point would invalidate the slot-based bound on actual coverage.
      if (m_ctrl->m_priority_buffer.size() != 0) {
        throw std::runtime_error("DDR5SameBank: maintenance remained queued past its refresh slot");
      }
      if ((m_event - 1) % BA_COUNT == 0) {
        m_refreshed.fill(false);
      }
      m_next_bank = choose_bank();
      m_refreshed[m_next_bank] = true;
      m_last_slot[m_next_bank] = m_event;
      m_admitted.fill(0);
    }
    for (const auto& rank : m_rank_targets) {
      auto address = rank[m_next_bank];
      // Channel IDs are assigned during controller setup, after manager init.
      address[0] = m_ctrl->m_device.m_root->m_node_id;
      Request request(address, Request::Cmd, m_command);
      if (!m_ctrl->priority_send(request)) {
        throw std::runtime_error("DDR5SameBank: priority buffer cannot accept REFsb");
      }
    }
    m_next_bank = (m_next_bank + 1) % m_rank_targets.front().size();
    m_next_due = due(++m_event);
  }
};

}  // namespace Ramulator
