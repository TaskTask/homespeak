// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
#pragma once
// When the device tries its link again (#166). Portable: no ESP-IDF, so the host tests (esphome/tests) build it.
//
// The rule: a device that knows where its server is keeps trying it, with backoff (2, 5, 10, 30, 60 s), forever.
// After a few failed connects it looks the server up over mDNS in case it moved. A lookup that finds nothing sends it
// back to the address it knows, never round the lookup again. The server's advert can be off (HOMESPEAK_MDNS=off),
// and then a device that had dropped into the lookup searched every 10 s and never tried its server again. That
// happened on Dec 23 2026 after a server restart, at a 7 kB internal RAM low. It never reboots for this: a server
// that is down is waited for (the owner's rule).
//
// Stuck links are noticed by time, not left to events that may never come. A connect with no answer in
// kConnectTimeoutS, a lookup with none in kFindTimeoutS, and a link the client says is down while no event said so
// are all counted as a failed attempt. An old client whose teardown hasn't finished in kReapStuckS is given up (its
// memory is lost, the link isn't).

namespace hs_core {

struct Retry {
  double delay_s = 0.0;
  bool find = false;  // look the server up (mDNS) instead of connecting to the known address
};

struct Reconnect {
  static constexpr int kFailuresToFind = 5;  // failed connects before looking the server up again
  static constexpr double kFindAgainS = 10.0;     // no address known yet: look again after this long
  static constexpr double kConnectTimeoutS = 30.0;  // the client's own network timeout is 10 s, TLS on top
  static constexpr double kFindTimeoutS = 60.0;     // the lookup is 3 s, behind whatever the worker is doing
  static constexpr double kDeadLinkS = 15.0;        // the client says down, and no event came
  static constexpr double kReapStuckS = 30.0;       // an old client still being torn down

  static double delay_for(int failures) {
    static const double kDelays[] = {2, 5, 10, 30, 60};
    int i = failures - 1;
    if (i < 0)
      i = 0;
    if (i > 4)
      i = 4;
    return kDelays[i];
  }

  // The link dropped or never came up. `count_failure`: it never came up (a connect that failed). `can_find`: the
  // server was found over mDNS, not typed into the YAML. `failures` is the count of connects in a row that failed.
  static Retry link_lost(int &failures, bool count_failure, bool can_find) {
    if (count_failure)
      failures++;
    Retry r;
    r.delay_s = delay_for(failures);
    if (failures >= kFailuresToFind && can_find) {
      failures = 0;
      r.find = true;
    }
    return r;
  }

  // The mDNS lookup found nothing (or never answered). With a known address it goes back to that one, and the
  // backoff starts again. Without one there is nothing to try but looking again.
  static Retry find_failed(bool have_address) {
    Retry r;
    r.delay_s = have_address ? delay_for(1) : kFindAgainS;
    r.find = !have_address;
    return r;
  }
};

}  // namespace hs_core
