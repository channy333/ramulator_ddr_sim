#include <DRAMPower/standards/ddr5/DDR5Core.h>
#include <DRAMPower/standards/ddr5/core_calculation_DDR5.h>
#include <DRAMUtils/memspec/MemSpec.h>
#include <nlohmann/json.hpp>
#include <algorithm>
#include <charconv>
#include <cmath>
#include <fstream>
#include <iostream>
#include <limits>
#include <map>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

using json = nlohmann::json;
using namespace DRAMPower;
using u64 = uint64_t;

static std::string trim(std::string s) {
    const auto a=s.find_first_not_of(" \t\r\n");
    return a==s.npos ? "" : s.substr(a,s.find_last_not_of(" \t\r\n")-a+1);
}
static std::vector<std::string> split(const std::string& s) {
    std::vector<std::string> v; std::istringstream in(s); std::string x;
    while(std::getline(in,x,',')) v.push_back(trim(x));
    return v;
}
static int64_t integer(const std::string& s) {
    int64_t x=0; const auto r=std::from_chars(s.data(),s.data()+s.size(),x);
    if(r.ec!=std::errc{} || r.ptr!=s.data()+s.size()) throw std::runtime_error("Invalid integer: "+s);
    return x;
}
static json parts(const energy_t& e) {
    const auto a=e.aggregated_bank_energy();
    return {{"ACT",a.E_act},{"PRE",a.E_pre},{"RD",a.E_RD+a.E_RDA},
            {"WR",a.E_WR+a.E_WRA},{"REFab",a.E_ref_AB},{"REFsb",a.E_ref_SB},
            {"background_active",a.E_bg_act},{"background_precharged",a.E_bg_pre},
            {"powerdown_active",e.E_PDNA},{"powerdown_precharged",e.E_PDNP},
            {"self_refresh",e.E_sref},{"other",e.E_dsm+e.E_refab}};
}
static json diff(const json& end,const json& begin) {
    json out=json::object();
    for(auto it=end.begin();it!=end.end();++it) {
        const double x=it.value().get<double>()-begin.at(it.key()).get<double>();
        if(!std::isfinite(x) || x < -1e-16) throw std::runtime_error("Negative/nonfinite energy component: "+it.key());
        out[it.key()]=std::max(0.0,x);
    }
    return out;
}
static json bank_counts(const command_stats_t& s) {
    return {{"ACT",s.act},{"PRE_effective",s.pre},{"RD",s.reads},{"WR",s.writes},
            {"RDA",s.readAuto},{"WRA",s.writeAuto},
            {"REFab_bank_targets",s.refAllBank},{"REFsb_bank_targets",s.refSameBank}};
}

// This catches lost warmup/state and coordinate errors, not every JEDEC timing.
struct BankState {
    bool open=false;
    bool refreshing=false;
    u64 available=0, activated=0;
    u64 auto_pre=std::numeric_limits<u64>::max();
};

int main(int argc,char** argv) {
  try {
    if(argc!=2) throw std::runtime_error("Usage: ddr5_replay JOB.json");
    std::ifstream jf(argv[1]); if(!jf) throw std::runtime_error("Cannot open job");
    json job; jf>>job;
    const auto parsed=DRAMUtils::parse_memspec_from_file(job.at("memspec").get<std::string>());
    if(!parsed) throw std::runtime_error("Cannot parse DDR5 memspec");
    MemSpecDDR5 ms=MemSpecDDR5::from_memspec(*parsed);
    if(ms.numberOfRanks!=1) throw std::runtime_error("This adapter supports one rank per trace");
    const u64 begin=job.at("begin_cycle"), end=job.at("end_cycle"), origin=job.at("clock_origin");
    if(end<=begin || origin>1) throw std::runtime_error("Invalid window/origin");
    DDR5Core core(ms); Calculation_DDR5 calc(ms);
    auto snapshot=[&](u64 t) { SimulationStats s; core.getWindowStats(t,s); return s; };
    SimulationStats initial; bool begun=false;
    std::vector<BankState> state(ms.numberOfBanks);
    auto advance=[&](u64 t) {
        for(auto& b:state) {
            if(b.refreshing && t>=b.available) b.refreshing=false;
            if(b.auto_pre<=t) {
                b.open=false; b.refreshing=false;
                b.available=b.auto_pre+ms.memTimingSpec.tRP;
                b.auto_pre=std::numeric_limits<u64>::max();
            }
        }
    };
    const std::map<std::string,CmdType> mapping={{"ACT",CmdType::ACT},{"RD",CmdType::RD},
        {"WR",CmdType::WR},{"RDA",CmdType::RDA},{"WRA",CmdType::WRA},
        {"PREpb",CmdType::PRE},{"PREab",CmdType::PREA},{"PREsb",CmdType::PRESB},
        {"REFab",CmdType::REFA},{"REFsb",CmdType::REFSB}};
    std::ifstream in(job.at("trace").get<std::string>()); if(!in) throw std::runtime_error("Cannot open trace");
    std::string line; if(!std::getline(in,line)) throw std::runtime_error("Empty trace");
    auto header=split(line); std::map<std::string,size_t> h;
    for(size_t i=0;i<header.size();++i) {
        if(!h.emplace(header[i],i).second) throw std::runtime_error("Duplicate CSV field");
    }
    for(const auto* k:{"clock","command","Channel","Rank","BankGroup","Bank","Row","Column"})
        if(!h.count(k)) throw std::runtime_error(std::string("Missing CSV field: ")+k);
    std::map<std::string,u64> counts;
    u64 rows=0,warmup=0,last=0; bool any=false;
    while(std::getline(in,line)) {
        if(trim(line).empty()) continue;
        ++rows;
        try {
            const auto v=split(line);
            if(v.size()!=header.size()) throw std::runtime_error("CSV column count mismatch");
            auto val=[&](const char* k){return integer(v.at(h.at(k)));};
            const int64_t clk=val("clock");
            if(clk<static_cast<int64_t>(origin)) throw std::runtime_error("Clock precedes origin");
            const auto name=v.at(h.at("command"));
            const auto delays=job.value("command_delays",json::object());
            const u64 t=static_cast<u64>(clk)-origin+delays.value(name,u64{0});
            if(any && t<last) throw std::runtime_error("Unsorted trace");
            any=true; last=t;
            if(!begun && t>=begin) { initial=snapshot(begin); begun=true; }
            if(t>=end) break; // half-open [begin,end); no workload cleanup
            if(!mapping.count(name)) throw std::runtime_error("Unsupported command (not silently ignored): "+name);
            const auto mode=job.value("refresh",std::string{});
            if((name=="REFab" && mode!="allbank") || (name=="REFsb" && mode!="refsb"))
                throw std::runtime_error("Refresh command disagrees with fixed refresh mode");
            if(val("Channel")!=0 || val("Rank")!=0) throw std::runtime_error("Only channel 0 / rank 0 supported");
            const int64_t bg=val("BankGroup"), ba=val("Bank");
            const bool single=name=="ACT" || name=="PREpb" || name=="RD" || name=="WR" || name=="RDA" || name=="WRA";
            const bool same=name=="PREsb" || name=="REFsb";
            if((single || same) && (ba<0 || ba>=static_cast<int64_t>(ms.banksPerGroup))) throw std::runtime_error("Bank ID out of range");
            if(single && (bg<0 || bg>=static_cast<int64_t>(ms.numberOfBankGroups))) throw std::runtime_error("Bank group out of range");
            const size_t bank=single ? static_cast<size_t>(bg)*ms.banksPerGroup+ba : same ? ba : 0;
            std::vector<size_t> targets;
            if(single) targets.push_back(bank);
            else if(same) for(size_t g=0;g<ms.numberOfBankGroups;++g) targets.push_back(g*ms.banksPerGroup+ba);
            else for(size_t b=0;b<ms.numberOfBanks;++b) targets.push_back(b);
            advance(t);
            for(auto b:targets) {
                auto& s=state[b];
                const bool pre=name=="PREpb" || name=="PREab" || name=="PREsb";
                // PREA/PRESB can cover a bank already closed by a recent PRE.
                // DDR5Core treats PRE of a precharged bank as a no-op; it must
                // neither wait for nor restart that bank's existing tRP.
                // A refresh in progress is different and remains protected.
                const bool redundant_pre=pre && !s.open && !s.refreshing;
                if(t<s.available && !redundant_pre) throw std::runtime_error(
                    "Command during refresh/precharge recovery: command="+name+
                    " bank="+std::to_string(b)+" internal_cycle="+std::to_string(t)+
                    " available_cycle="+std::to_string(s.available));
                if(name=="ACT") {
                    if(s.open) throw std::runtime_error("ACT on open bank");
                    s.open=true; s.activated=t;
                } else if(name=="RD" || name=="WR" || name=="RDA" || name=="WRA") {
                    if(!s.open || s.auto_pre!=std::numeric_limits<u64>::max()) throw std::runtime_error("RD/WR without open row; trace warmup may be missing");
                    if(name=="RDA" || name=="WRA") {
                        const auto offset=name=="RDA" ? ms.prechargeOffsetRD : ms.prechargeOffsetWR;
                        s.auto_pre=std::max(s.activated+ms.memTimingSpec.tRAS,t+offset);
                    }
                } else if(name=="REFab" || name=="REFsb") {
                    if(s.open) throw std::runtime_error("Refresh target is open");
                    s.refreshing=true;
                    s.available=t+(name=="REFab" ? ms.memTimingSpec.tRFC : ms.memTimingSpec.tRFCsb);
                } else if(s.open) {
                    s.open=false; s.available=t+ms.memTimingSpec.tRP;
                    s.auto_pre=std::numeric_limits<u64>::max();
                }
            }
            const auto row=val("Row"), col=val("Column");
            if(name=="ACT" && (row<0 || row>=job.at("rows").get<int64_t>())) throw std::runtime_error("ACT row out of range");
            if((name=="RD" || name=="WR" || name=="RDA" || name=="WRA") && (col<0 || col>=job.at("columns").get<int64_t>())) throw std::runtime_error("Column out of range");
            // DRAMPower's core RankMapping expects a FLAT bank ID; bankGroup is ignored.
            core.doCommand(Command(t,mapping.at(name),TargetCoordinate(bank,0,0,std::max<int64_t>(0,row),std::max<int64_t>(0,col))));
            if(t>=begin) ++counts[name]; else ++warmup;
        } catch(const std::exception& e) {
            throw std::runtime_error("Trace row "+std::to_string(rows+1)+": "+e.what());
        }
    }
    if(!begun) initial=snapshot(begin);
    const auto final=snapshot(end);
    const auto e0=calc.calcEnergy(initial), e1=calc.calcEnergy(final);
    auto components=diff(parts(e1),parts(e0));
    double total=0; for(auto it=components.begin();it!=components.end();++it) total+=it.value().get<double>();
    const double upstream_total=e1.total()-e0.total();
    if(std::abs(total-upstream_total)>std::max(1e-15,std::abs(total)*1e-9)) throw std::runtime_error("Energy component sum differs from DRAMPower total");
    json banks=json::array();
    for(size_t b=0;b<ms.numberOfBanks;++b) {
        json c0=bank_counts(initial.bank[b].counter), c1=bank_counts(final.bank[b].counter), dc=json::object();
        for(auto it=c1.begin();it!=c1.end();++it) dc[it.key()]=it.value().get<u64>()-c0.at(it.key()).get<u64>();
        banks.push_back({{"bank",b},{"counts",dc},{"active_cycles",final.bank[b].cycles.act-initial.bank[b].cycles.act}});
    }
    const auto& r0=initial.rank_total[0].cycles; const auto& r1=final.rank_total[0].cycles;
    const u64 act=r1.act-r0.act, pre=r1.pre-r0.pre;
    if(act+pre!=end-begin) throw std::runtime_error("Rank state durations do not sum to ROI");
    std::cout<<json({{"schema_version",1},{"energy_scope","DRAM core VDD+VPP only"},
        {"adapter_revision","precharge-noop-v2"},
        {"components_J",components},{"core_energy_J",total},
        {"roi_command_counts",counts},{"warmup_commands",warmup},{"trace_rows_read",rows},
        {"begin_cycle",begin},{"end_cycle",end},
        {"rank_active_cycles",act},{"rank_precharged_cycles",pre},{"bank_stats",banks}}).dump(2)<<'\n';
    return 0;
  } catch(const std::exception& e) {
    std::cerr<<"Energy analysis failed: "<<e.what()<<'\n'; return 1;
  }
}
