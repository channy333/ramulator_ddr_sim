#include <array>
#include <bit>
#include <cstdint>
#include <fstream>
#include <stdexcept>
#include <string>

#include "ramulator/base/base.h"
#include "ramulator/controller/controller_base.h"
#include "ramulator/controller/plugin/i_controller_plugin.h"
#include "ramulator/dram/dram_spec.h"

namespace Ramulator {

// Passive observer. Retains row/refresh state across the stats reset that starts
// decode, then records queue arrival and RD/WR issue on the same DRAM clock.
class KVRefreshTrace : public IControllerPlugin, public Implementation {
  RAMULATOR_REGISTER_IMPLEMENTATION(IControllerPlugin, KVRefreshTrace, "KVRefreshTrace")

 public:
  void init() override {
    RAMULATOR_PARSE_PARAM(m_path, std::string, "path").required();
  }

  void setup(IFrontEnd*, IMemorySystem*) override {
    static_assert(std::endian::native == std::endian::little);
    m_ctrl = cast_parent<ControllerBase>();
    const auto& spec = *m_ctrl->m_device.m_spec;
    if (spec.standard_name != "DDR5" || spec.get_level_size("Rank") != 1 ||
        spec.get_level_size("BankGroup") != 8 || spec.get_level_size("Bank") != 4 ||
        m_ctrl->get_tx_bytes() != 64) {
      throw std::runtime_error("KVRefreshTrace expects single-rank DDR5 with 8 BG, 4 BA, 64 B bursts");
    }
    m_ref = spec.get_command_id("REFsb");
    m_presb = spec.get_command_id("PREsb");
    m_prepb = spec.get_command_id("PREpb");
    m_preab = spec.get_command_id("PREab");
    m_refab = spec.get_command_id("REFab");
    m_act = spec.get_command_id("ACT");
    m_rda = spec.get_command_id("RDA");
    m_wra = spec.get_command_id("WRA");
    m_row = spec.get_level_id("Row");
    m_rfc = spec.get_timing_value("nRFCsb");
    m_refi = spec.get_timing_value("nREFI");
    m_tck = spec.get_timing_value("tCK_ps");
  }

  void reset_stats() override {
    if (!m_ctrl || m_ctrl->m_clk == 0) return;
    if (m_trace.is_open()) m_trace.close();
    m_trace.exceptions(std::ios::failbit | std::ios::badbit);
    m_trace.open(m_path + ".ch" + std::to_string(m_ctrl->m_channel_id), std::ios::binary | std::ios::trunc);
    m_trace.write("KVREF001", 8);
    const std::array<uint64_t, 4> header{clock(), m_rfc, m_refi, m_tck};
    m_trace.write(reinterpret_cast<const char*>(header.data()), sizeof(header));
    // Preserve the one REFsb window that can cross the decode boundary.
    if (m_refresh_ordinal && m_last_refresh + m_rfc > clock()) {
      record(m_last_refresh, m_refresh_ordinal, Refresh, m_last_ba);
    }
  }

  void on_issue(const Request& req) override {
    const int command = req.command;
    auto& device = m_ctrl->m_device;
    if (command == m_refab) {
      throw std::runtime_error("KVRefreshTrace expects the REFsb-only baseline");
    }
    if (command == m_act) {
      auto& bank = m_banks.at(device.get_flat_bank_id(req.addr_vec));
      const int row = req.addr_vec[m_row];
      if (row == bank.reopen_row) {
        record(clock(), 0, Reopen, req.addr);
      }
      bank = BankState{.open_row = row};
    } else if (command == m_presb || command == m_prepb || command == m_preab) {
      device.for_each_target_bank(command, req.addr_vec, [&](int flat) {
        auto& bank = m_banks.at(flat);
        if (command == m_presb && req.final_command == m_ref && bank.open_row >= 0) {
          bank.prepared_row = bank.open_row;
          bank.prepared_id = req.id;
        }
        bank.open_row = -1;
      });
    } else if (command == m_ref) {
      m_last_ba = req.addr_vec[device.m_bank_level];
      m_last_refresh = clock();
      ++m_refresh_ordinal;
      record(m_last_refresh, m_refresh_ordinal, Refresh, m_last_ba);
      device.for_each_target_bank(command, req.addr_vec, [&](int flat) {
        auto& bank = m_banks.at(flat);
        const int row = bank.prepared_id == req.id ? bank.prepared_row : -1;
        bank = BankState{.reopen_row = row};
      });
    } else if (command == req.final_command && device.m_spec->command_meta[command].is_accessing &&
               (req.type_id == Request::Type::Read || req.type_id == Request::Type::Write)) {
      if (command == m_rda || command == m_wra) {
        m_banks.at(device.get_flat_bank_id(req.addr_vec)).open_row = -1;
      }
      record(clock(), req.arrive, req.type_id == Request::Type::Read ? Read : Write, req.addr);
    }
  }

  void finalize() override {
    if (m_trace.is_open()) {
      record(clock(), 0, End, 0);
      m_trace.close();
    }
  }

 private:
  enum Event : uint64_t { Read = 0, Write = 1, Refresh = 2, Reopen = 3, End = 4 };
  struct BankState {
    int open_row = -1;
    int prepared_row = -1;
    int reopen_row = -1;
    int64_t prepared_id = -1;
  };

  uint64_t clock() const { return m_ctrl->m_clk; }

  void record(uint64_t tick, uint64_t auxiliary, Event type, uint64_t value) {
    if (!m_trace.is_open()) return;
    const uint64_t payload = type == Refresh ? value << 6 : value & ~uint64_t{63};
    const std::array<uint64_t, 3> entry{tick, auxiliary, payload | type};
    m_trace.write(reinterpret_cast<const char*>(entry.data()), sizeof(entry));
  }

  ControllerBase* m_ctrl = nullptr;
  std::string m_path;
  std::ofstream m_trace;
  std::array<BankState, 32> m_banks;
  int m_ref, m_presb, m_prepb, m_preab, m_refab, m_act, m_rda, m_wra, m_row;
  uint64_t m_rfc, m_refi, m_tck;
  uint64_t m_refresh_ordinal = 0;
  uint64_t m_last_refresh = 0;
  unsigned m_last_ba = 0;
};

}  // namespace Ramulator
