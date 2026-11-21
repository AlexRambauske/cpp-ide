#include <bits/stdc++.h>

using namespace std;

typedef long long ll;

int main() 
{
    ll amountq, amount;
    scanf("%lld", &amountq);
    while(amountq--) 
    {
        scanf("%lld", &amount);
        vector<ll> values(amount);
        for(ll i = 0; i < amount; i++) 
        {
            scanf("%lld", &values[i]);
        }
    }
}