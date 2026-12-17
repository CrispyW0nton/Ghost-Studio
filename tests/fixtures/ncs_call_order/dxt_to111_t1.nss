void sub1(string sParam1, int nParam2);
int sub2();
int sub3();
int sub4();
int sub5();
string sub6();

void main() {
    sub1("wp_dxm111_t1", 1);
}

void sub1(string sParam1, int nParam2) {
    if (GetEnteringObject() == GetFirstPC()) {
        int nLocal1 = 0;
        if (nParam2 == 1) {
            nLocal1 = sub2();
        } else {
            if (nParam2 == 3) {
                nLocal1 = sub4();
            } else {
                nLocal1 = sub5();
            }
        }
        if (nLocal1) {
            string sLocal5 = sub6();
            StartNewModule(sLocal5, sParam1);
        }
    }
}

int sub2() {
    int nLocal1 = 0;
    int nLocal2 = GetGlobalNumber("DXM_MAIN_STAGE");
    int nLocal3 = sub3();
    if (GetGlobalNumber("DXM_ENDING") != 0) {
        nLocal1 = 1;
    } else {
        if (nLocal2 < 80) {
            if (nLocal2 >= 68) {
                nLocal1 = nLocal3;
            }
        }
    }
    return nLocal1;
}

int sub3() {
    int nLocal1 = 0;
    int nLocal2 = GetGlobalNumber("DXM_FINAL_PATH");
    if (nLocal2 >= 1) {
        if (nLocal2 <= 4) {
            nLocal1 = 1;
        }
    }
    return nLocal1;
}

int sub4() {
    int nLocal1 = 0;
    int nLocal2 = GetGlobalNumber("DXM_MAIN_STAGE");
    if (GetGlobalNumber("DXM_ENDING") != 0) {
        nLocal1 = 1;
    } else {
        if (nLocal2 < 80) {
            if (nLocal2 >= 75) {
                if (GetGlobalNumber("DXM_FINAL_PATH") == 2) {
                    nLocal1 = 1;
                }
            }
        }
    }
    return nLocal1;
}

int sub5() {
    int nLocal1 = 0;
    int nLocal2 = GetGlobalNumber("DXM_MAIN_STAGE");
    int nLocal3 = sub3();
    if (GetGlobalNumber("DXM_ENDING") != 0) {
        nLocal1 = 1;
    } else {
        if (nLocal2 < 80) {
            if (nLocal2 >= 70) {
                nLocal1 = nLocal3;
            }
        }
    }
    return nLocal1;
}

string sub6() {
    string sLocal1 = "dxm_111";
    if (GetGlobalNumber("DXM_ENDING") != 0) {
        sLocal1 = "dxm_111p";
    }
    return sLocal1;
}
